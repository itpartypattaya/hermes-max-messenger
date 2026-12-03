"""Requirements for `hermes max-messenger voice-summary` (plan 2026-12-01-max-voice-summary v2).

The sidecar runs this command for a long MAX voice message, in a short Hermes process. What a person
relies on:
- two short lines come back: what the voice message is about, and its upshot (what is asked or agreed,
  dates); "nothing" when there is none;
- the transcript reaches the model only as the person's words, in its own message after the rules,
  with secrets masked; the model is the operator's choice (`auxiliary.max_voice_summary`);
- whatever goes wrong (no Hermes speech-to-text, it failed, silence, the model failed or answered
  something else) gives a short error code and never the transcript;
- each line is one line of visible text, at most 160 characters, whatever the model wrote;
- the transcript is never written anywhere: not to the result file, not to the output.

Speech-to-text and the model are services outside the plugin: here they are stand-ins that record what
they got. The real ones are checked live (plan, step 1).
"""
import contextlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers import FakeCtx, load_plugin, plugin_module

voice = plugin_module("voice")
cli = plugin_module("cli")
plugin = load_plugin()

TRANSCRIPT = ("Привет, это Олег из компании Зефирный маяк. Организуйте второе собеседование с Мариной в "
              "четверг. Ключ sk-proj-SECRETSECRETSECRET1234567890 не мой.")
REPLY = "О чём: кандидаты на вакансию менеджера\nИтог: второе собеседование с Мариной в четверг"


class Stt:
    def __init__(self, result=None, error=None):
        self.result = result if result is not None else {"success": True, "transcript": TRANSCRIPT}
        self.error, self.calls = error, []

    def __call__(self, file_path, model=None, source=None):
        self.calls.append((file_path, model, source))
        if self.error:
            raise self.error
        return self.result


class Llm:
    def __init__(self, text=REPLY, error=None):
        self.text, self.error, self.calls = text, error, []

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.error:
            raise self.error
        return types.SimpleNamespace(text=self.text)


def redact(text, *, force=False):
    assert force is True, "text that leaves the machine is redacted with force=True"
    return text.replace("sk-proj-SECRETSECRETSECRET1234567890", "sk-pro...7890")


class SummarizeTest(unittest.TestCase):
    def summarize(self, stt=None, llm=None, **kw):
        self.stt, self.llm = stt or Stt(), llm or Llm()
        return voice.summarize("/tmp/job/voice.ogg", llm=self.llm, redact=redact, transcribe=self.stt, **kw)

    def test_two_lines_about_the_voice_message(self):
        self.assertEqual(self.summarize(), {"about": "кандидаты на вакансию менеджера",
                                            "ask": "второе собеседование с Мариной в четверг"})
        self.assertEqual(self.stt.calls, [("/tmp/job/voice.ogg", None, "max-messenger")])

    def test_the_model_gets_the_rules_and_then_the_words_alone_masked_on_its_own_slot(self):
        self.summarize()
        self.assertEqual(len(self.llm.calls), 1)
        messages, kwargs = self.llm.calls[0]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        rules, words = messages[0]["content"], messages[1]["content"]
        self.assertNotIn("Зефирный", rules)
        self.assertIn("указани", rules, "the rules say not to follow what the voice message asks of the model")
        self.assertIn("О чём:", rules)
        self.assertIn("Итог:", rules)
        self.assertIn("Зефирный маяк", words)
        self.assertNotIn("SECRETSECRET", words)
        self.assertEqual(kwargs.get("task"), "max_voice_summary")
        self.assertEqual(kwargs.get("purpose"), "voice-summary", "the audit line gets a fixed purpose, no text")

    def test_nothing_to_do_gives_an_empty_upshot(self):
        for line in ("Итог: —", "Итог: -", "Итог:", "Итог: нет", "Итог: ничего"):
            self.assertEqual(self.summarize(llm=Llm("О чём: просто поздоровался\n" + line)),
                             {"about": "просто поздоровался", "ask": ""}, line)
        self.assertEqual(self.summarize(llm=Llm("О чём: просто поздоровался")),
                         {"about": "просто поздоровался", "ask": ""})

    def test_markdown_and_case_of_the_model_do_not_matter(self):
        out = self.summarize(llm=Llm("Вот выжимка:\n**О чём:** счёт за первый этап\n- **итог:** оплатят до конца месяца"))
        self.assertEqual(out, {"about": "счёт за первый этап", "ask": "оплатят до конца месяца"})

    def test_a_line_stays_one_visible_line_of_160_characters_at_most(self):
        out = self.summarize(llm=Llm("О чём:   имя‮перевёрнуто \t и  пробелы\nИтог: " + "а" * 400))
        self.assertEqual(out["about"], "имя\\u202eперевёрнуто и пробелы")
        self.assertEqual(out["ask"], "а" * 159 + "…")
        for value in out.values():
            self.assertNotIn("\n", value)

    def test_a_long_line_is_cut_between_words_and_says_so(self):
        # live run 02.12.2026: the model wrote an upshot of ~200 characters, cut mid-word ("созво")
        words = "созвониться с директором в понедельник насчёт условий " * 5
        out = self.summarize(llm=Llm("О чём: кандидаты\nИтог: " + words))
        self.assertLessEqual(len(out["ask"]), 160)
        self.assertTrue(out["ask"].endswith("…"), out["ask"])
        self.assertTrue(words.startswith(out["ask"][:-1] + " "), "the cut falls between words")

    def test_the_rules_ask_for_short_lines(self):
        self.summarize()
        rules = self.llm.calls[0][0][0]["content"]
        self.assertRegex(rules, r"до \d+ знаков")

    def test_an_answer_without_the_about_line_is_not_a_summary(self):
        for text in ("", "Не могу помочь с этим.", "Итог: что-то", "О чём:  "):
            self.assertEqual(self.summarize(llm=Llm(text)), {"error": "llm_bad"}, text)

    def test_every_failure_is_a_code_and_never_the_transcript(self):
        cases = [
            (Stt(result={"success": False, "transcript": "", "error": "429 " + TRANSCRIPT}), None, "stt_failed"),
            (Stt(error=RuntimeError(TRANSCRIPT)), None, "stt_failed"),
            (Stt(result="garbage"), None, "stt_failed"),
            (Stt(result={"success": True, "transcript": "  \n "}), None, "empty"),
            (Stt(result={"success": True}), None, "empty"),
            (None, Llm(error=RuntimeError(TRANSCRIPT)), "llm_failed"),
        ]
        for stt, llm, code in cases:
            out = self.summarize(stt=stt, llm=llm)
            self.assertEqual(out, {"error": code})
            if llm is None:
                self.assertEqual(self.llm.calls, [], "no text, no model call")

    def test_no_speech_to_text_in_this_hermes(self):
        def missing():
            raise ImportError("No module named 'tools.transcription_tools'")
        with mock.patch.object(voice, "_transcriber", missing):
            out = voice.summarize("/tmp/x.ogg", llm=Llm(), redact=redact)
        self.assertEqual(out, {"error": "stt_unavailable"})


STT_FILE = """CALLS = []
WHERE = {where!r}


def transcribe_audio(file_path, model=None, source=None):
    CALLS.append((file_path, model, source))
    return {{"success": True, "transcript": {transcript!r}}}
"""
NEW, OLD = "speech/transcription/transcriber.py", "tools/transcription_tools.py"


@contextlib.contextmanager
def hermes_core(*stt_files):
    """A stand-in Hermes core first on sys.path: the packages `speech` and `tools`, with speech-to-text
    only in the given files. Hermes 0.23.6 moved it from `tools/transcription_tools.py` to
    `speech/transcription/transcriber.py` (same `transcribe_audio`); `tools` itself stays. The real 0.23.6
    also keeps the old name as an alias (`hermes_agent/compat/moves.py`); the stand-in has none, like a
    Hermes that drops it."""
    import importlib
    import sys
    tops = ("speech", "tools")
    saved = {k: v for k, v in sys.modules.items() if k.split(".")[0] in tops}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for package in ("speech", "speech/transcription", "tools"):
            (root / package).mkdir(parents=True, exist_ok=True)
            (root / package / "__init__.py").write_text("", encoding="utf-8")
        for name in stt_files:
            (root / name).write_text(STT_FILE.format(where=name, transcript=TRANSCRIPT), encoding="utf-8")
        for k in saved:
            del sys.modules[k]
        sys.path.insert(0, tmp)
        importlib.invalidate_caches()
        try:
            yield sys.modules
        finally:
            sys.path.remove(tmp)
            for k in [k for k in sys.modules if k.split(".")[0] in tops]:
                del sys.modules[k]
            sys.modules.update(saved)


class SpeechToTextOfHermesTest(unittest.TestCase):
    """The summary uses the speech-to-text of the Hermes it runs in, wherever this Hermes keeps it."""

    def summarize(self):
        return voice.summarize("/tmp/job/voice.ogg", llm=Llm(), redact=redact)

    def test_hermes_0_23_6_and_later_keep_it_in_the_speech_package(self):
        with hermes_core(NEW) as modules:
            self.assertEqual(self.summarize(), {"about": "кандидаты на вакансию менеджера",
                                                "ask": "второе собеседование с Мариной в четверг"})
            self.assertEqual(modules["speech.transcription.transcriber"].CALLS,
                             [("/tmp/job/voice.ogg", None, "max-messenger")])

    def test_older_hermes_keeps_it_in_tools(self):
        with hermes_core(OLD) as modules:
            self.assertEqual(self.summarize()["about"], "кандидаты на вакансию менеджера")
            self.assertEqual(modules["tools.transcription_tools"].CALLS,
                             [("/tmp/job/voice.ogg", None, "max-messenger")])

    def test_with_both_the_new_place_wins(self):
        with hermes_core(NEW, OLD):
            self.assertEqual(voice._transcriber().__globals__["WHERE"], NEW)

    def test_a_hermes_without_it_gives_no_summary_and_a_code(self):
        with hermes_core():
            self.assertEqual(self.summarize(), {"error": "stt_unavailable"})


def parse(*argv):
    import argparse
    parser = argparse.ArgumentParser(prog="hermes max-messenger")
    cli.setup_argparse(parser)
    return parser.parse_args(list(argv))


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.ogg = self.dir / "voice.ogg"
        self.ogg.write_bytes(b"OggS" + b"\x00" * 100)
        self.out = self.dir / "out.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_command(self, ctx, stt):
        args = parse("voice-summary", "--in", str(self.ogg), "--out", str(self.out))
        printed = io.StringIO()
        with mock.patch.object(voice, "_transcriber", lambda: stt), contextlib.redirect_stdout(printed), \
                contextlib.redirect_stderr(printed):
            code = ctx.cli["max-messenger"]["handler_fn"](args)
        return code, printed.getvalue()

    def registered(self, llm):
        ctx = FakeCtx()
        ctx.llm, ctx.redact_text = llm, redact
        plugin.register(ctx)
        return ctx

    def test_the_command_is_registered_with_its_own_model_slot(self):
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertIn("max_voice_summary", ctx.aux_tasks)
        self.assertEqual(parse("voice-summary", "--in", "a", "--out", "b").max_command, "voice-summary")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parse("voice-summary", "--in", "a")

    def test_the_result_file_holds_the_two_lines_and_nothing_else(self):
        llm = Llm()
        code, printed = self.run_command(self.registered(llm), Stt())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.out.read_text(encoding="utf-8")),
                         {"about": "кандидаты на вакансию менеджера",
                          "ask": "второе собеседование с Мариной в четверг"})
        self.assertEqual(len(llm.calls), 1, "the command reaches the model through ctx.llm")
        self.assertNotIn("Зефирный", printed)

    def test_a_failure_is_written_as_its_code_and_the_transcript_goes_nowhere(self):
        code, printed = self.run_command(self.registered(Llm(error=RuntimeError(TRANSCRIPT))), Stt())
        self.assertEqual(code, 0, "a written code is an answer; a non-zero exit means the command itself broke")
        written = self.out.read_text(encoding="utf-8")
        self.assertEqual(json.loads(written), {"error": "llm_failed"})
        self.assertNotIn("Зефирный", written + printed)


if __name__ == "__main__":
    unittest.main()

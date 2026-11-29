"""The sidecar: the one process that holds the MAX connection. Runs as `python -m sidecar.main`.

`protocol` is stdlib only and shared with the plugin; the other modules run only in the sidecar.
"""

"""The supervisor UI: a local web app that starts, watches and controls migration runs (``t2pbi ui``).

It never runs the graph itself: each run is a ``t2pbi`` process of its own, and the UI reads the
run's folder (``runs``), starts and stops processes (``launch``) and serves both over HTTP
(``server``) to the React front end in ``ui/`` at the repo root.
"""

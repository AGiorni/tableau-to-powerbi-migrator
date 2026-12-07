"""Refinement: an agent fixes what the deterministic pass got wrong, in rounds.

``problems`` is the issue list (severity, ranking, reconciling it after a round); ``review``
measures the project for it; ``agent`` is the agent's brief and tools, over the report's files
(``report_files``) and the model's (``model_files``); ``workspace`` makes every round a reviewable
git commit. The graph runs all of it only with ``t2pbi migrate --refine``.
"""

"""HTTP surface: two listeners, one of them internal.

- ui.py     :8790 the SPA + its API (the only thing Traefik routes)
- submit.py :8791 VM -> app machine API (never routed, machine token only)
"""

"""DXF Pipeline Head Loss Calculator — domain/orchestration package.

Layering rules (see HANDOFF.md §5) are load-bearing: do not import
customtkinter/tkinter anywhere below `app.py`, and do not let `geometry.py`
or `units.py` know about ezdxf or pandas-adjacent business logic that isn't
theirs.
"""

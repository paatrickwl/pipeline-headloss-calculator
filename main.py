"""Entry point for the DXF Pipeline Head Loss Calculator.

Offline desktop tool — no AI, no LLM, no network calls, no telemetry, no
database (HANDOFF.md §0/§2). Run this directly with `python main.py`, or
package it with PyInstaller per BUILD_WINDOWS.txt.
"""

from app import App


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()

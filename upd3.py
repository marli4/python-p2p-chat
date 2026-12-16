import pathlib

content = pathlib.Path(r"D:\vibetest2\PROGRESS.md").read_text()

addition = """
- 2026-12-13: /addr command added to the CLI TUI: shows the engine's own
  listen multiaddrs and the dialable multiaddr (for /connect). This makes
  it easy to obtain your own address for connecting a second instance
  via /connect. Tests: 82/82 still passing.
"""

content = content.rstrip() + "\n" + addition
pathlib.Path(r"D:\vibetest2\PROGRESS.md").write_text(content)
print("Updated PROGRESS.md")
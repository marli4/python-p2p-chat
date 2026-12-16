import pathlib

path = pathlib.Path(r"D:\vibetest2\src\safechat\ui\cli.py")
content = path.read_text()

# 1. Add /addr to dispatch
old_dispatch = """        elif cmd == "/nicklist":
            self._cmd_nicklist()
        else:
            self._output(f"Unknown command: {cmd}. Type /help.")"""
new_dispatch = """        elif cmd == "/nicklist":
            self._cmd_nicklist()
        elif cmd == "/addr":
            self._cmd_addr()
        else:
            self._output(f"Unknown command: {cmd}. Type /help.")"""
assert old_dispatch in content
content = content.replace(old_dispatch, new_dispatch)

# 2. Insert _cmd_addr before "# -- output helpers"
old_anchor = """        except Exception as exc:
            self._output(f"Failed to list nicknames: {exc}")

    # -- output helpers -----------------------------------------------------"""
new_anchor = """        except Exception as exc:
            self._output(f"Failed to list nicknames: {exc}")

    def _cmd_addr(self) -> None:
        \"\"\"Show this node's own listen (and dialable) multiaddrs.\"\"\"
        if not self.state.engine:
            self._output("Engine not running. Start the engine first.")
            return
        try:
            engine = self.state.engine
            addrs = engine.multiaddrs
            dial = engine.dial_multiaddr
            if addrs:
                self._output("Listen multiaddrs:")
                for a in addrs:
                    self._output(f"  {a}")
            else:
                self._output("No listen multiaddrs.")
            if dial:
                self._output(f"Dialable (for /connect): {dial}")
        except Exception as exc:
            self._output(f"Failed to get addresses: {exc}")

    # -- output helpers -----------------------------------------------------"""
assert old_anchor in content
content = content.replace(old_anchor, new_anchor)

# 3. Update HELP_TEXT
old_help = '''    "  /nicklist     Show known peers with nicknames"
)'''
new_help = '''    "  /nicklist     Show known peers with nicknames\\n"
    "  /addr         Show this node's own multiaddrs (for /connect)"
)'''
assert old_help in content
content = content.replace(old_help, new_help)

path.write_text(content)
print("Updated cli.py: added /addr command")
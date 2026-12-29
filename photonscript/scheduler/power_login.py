"""PS-325: a small window that saves the power switch login to .env.

`python -m photonscript.scheduler.power_login` opens it on the scope PC.
Jeremy types or pastes the user name and password there; only the two
PS_POWER_SWITCH_* lines of .env change. Values are never printed or logged,
and never leave this PC. Notepad is not used on purpose: it restores old
unsaved copies of .env, and saving one drops newer settings.
"""
from __future__ import annotations

import sys
from pathlib import Path

USER_KEY = "PS_POWER_SWITCH_USER"
PASS_KEY = "PS_POWER_SWITCH_PASSWORD"


def quote(value: str) -> str:
    """Single quotes, so #, spaces, double quotes and backslashes survive."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def save_login(path: Path, user: str, password: str) -> tuple[bool, str]:
    """Write the two lines, keep every other byte of the file, and read them
    back. On a mismatch the old file is put back. (ok, message); the message
    never holds a value."""
    from dotenv import dotenv_values
    from photonscript.shared.fileops import replace_retry
    if not user or not password:
        return False, "Enter both the user name and the password."
    if any(ord(c) < 32 for c in user + password):
        return False, "There is a line break or tab in there. Paste only the text itself."
    path = Path(path)
    old = path.read_bytes() if path.exists() else b""
    nl = "\r\n" if b"\r\n" in old else "\n"
    want = {USER_KEY: quote(user), PASS_KEY: quote(password)}
    out: list[str] = []
    for line in old.decode("utf-8").splitlines(keepends=True):
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in want:
            end = line[len(line.rstrip("\r\n")):] or nl
            out.append(f"{key}={want.pop(key)}{end}")
        else:
            out.append(line)
    if out and not out[-1].endswith("\n"):
        out[-1] += nl
    out += [f"{k}={v}{nl}" for k, v in want.items()]
    tmp = path.with_name(path.name + ".power-login.tmp")
    try:
        tmp.write_bytes("".join(out).encode("utf-8"))
        back = dotenv_values(tmp, encoding="utf-8")
        if back.get(USER_KEY) != user or back.get(PASS_KEY) != password:
            return False, "Not saved: .env cannot hold these characters exactly."
        replace_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True, "Saved."


def main(argv: list[str] | None = None) -> int:
    import tkinter as tk
    from photonscript.shared.envfile import env_path
    args = list(sys.argv[1:] if argv is None else argv)
    path = Path(args[0]) if args else env_path()
    done = {"ok": False}

    root = tk.Tk()
    root.title("PhotonScript: power switch login")
    root.attributes("-topmost", True)
    root.resizable(False, False)
    f = tk.Frame(root, padx=24, pady=20)
    f.pack()
    tk.Label(f, text="Observatory power switch login", font=("Segoe UI", 14, "bold")
             ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
    tk.Label(f, text=f"Saved only on this PC, in {path}", font=("Segoe UI", 9)
             ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 12))
    ents = []
    for i, (label, show) in enumerate((("User name", ""), ("Password", "\u2022"))):
        tk.Label(f, text=label, font=("Segoe UI", 11)).grid(row=2 + i, column=0, sticky="w",
                                                            padx=(0, 12), pady=4)
        e = tk.Entry(f, width=34, show=show, font=("Segoe UI", 11))
        e.grid(row=2 + i, column=1, pady=4)
        ents.append(e)
    msg = tk.Label(f, text="", font=("Segoe UI", 10), wraplength=400, justify="left")
    msg.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))

    def go(_ev=None):
        try:
            ok, text = save_login(path, ents[0].get().strip(), ents[1].get())
        except Exception as e:  # noqa: BLE001
            ok, text = False, f"Not saved: {type(e).__name__}"
        msg.config(text=text, fg="#1a7f37" if ok else "#b42318")
        if ok:
            done["ok"] = True
            for e in ents:
                e.delete(0, "end")
            root.after(1500, root.destroy)

    tk.Button(f, text="Save", width=12, command=go, font=("Segoe UI", 11)
              ).grid(row=5, column=1, sticky="e", pady=(12, 0))
    root.bind("<Return>", go)
    ents[0].focus_force()
    root.mainloop()
    print("saved" if done["ok"] else "closed without saving")
    return 0 if done["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

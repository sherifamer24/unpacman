# unpacman Portable for Windows

For 64-bit Windows 10 or 11. In File Explorer, right-click the ZIP and choose
**Extract All**, then double-click **Unpacman.exe** in the extracted folder.
It opens in your default browser. To close the app, choose **Quit** in
**Advanced settings → This computer**. Double-click the same EXE to reopen it.

The ZIP includes Python, the PDF reader, and the app. There is no installer or
administrator step. No WSL, Ubuntu, Git, or Node.js installation is needed.
To move the app, stop it and move the extracted folder. It keeps uploaded
papers in `papers/`, run history in `runs/`, and local application state in
`var/`. If you save an API key, it is stored in `var/keys/`. Keep that folder
private and remove saved keys before sharing an existing copy.

Open **Getting ready** and click **Continue with ChatGPT**. Sign in on OpenAI's
browser page and allow Unpacman to use your ChatGPT plan. Eligible requests
use that plan. No API key, CLI download, or terminal is needed. Open
**Manage usage** to view your limits in ChatGPT.

An older Windows build's Codex sign-in requires a one-time reconnection with
**Continue with ChatGPT**. Your papers and existing companions are kept when
you extract the new ZIP into the same parent folder after quitting Unpacman.
Use **Sign out of ChatGPT** before sharing a copy of the folder.

DeepSeek and OpenRouter are also available with their own API keys. The
selected service receives extracted paper text and relevant preferences. You can
generate Expert and Non-expert companions for individual papers and collections
and ask questions about selected passages. Companion text uses Markdown and
renders mathematics in the browser. Literature search uses the public arXiv
catalogue. Image-only scans need a searchable text layer for AI reading.

Claude subscription sign-in, model web research, proof-map generation,
LaTeX/PDF companion exports and in-app updates
are available only through the corresponding upstream edition. The portable
reader makes tool-free API calls. No commands or LaTeX supplied by a model run
on the computer.

## Build from source

With Python 3.13, uv and Go on the build machine, run this from the repository root:

```text
python tools/build_windows_portable.py
```

The resulting `dist/unpacman-windows-portable-x64.zip` contains the runtime and
locked Windows dependencies. The Windows build workflow tests the extracted
ZIP through the same EXE.

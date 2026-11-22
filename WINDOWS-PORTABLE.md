# unpacman Portable for Windows

For 64-bit Windows 10 or 11. Extract the entire ZIP to a writable folder and
double-click **Start unpacman.cmd**. The app opens in your default browser. Keep
the command window open while using the app. Use **Quit** in Advanced settings
or press **Ctrl+C** in that window to stop it. Extract to a short path if Windows
reports that a filename is too long.

The ZIP includes Python, the PDF reader, and the app. There is no installer or
administrator step. No WSL, Ubuntu, Git, or Node.js installation is needed.
To move the app, stop it and move the extracted folder. It keeps uploaded
papers in `papers/`, run history in `runs/`, and local application state in
`var/`. If you save an API key, it is stored in `var/keys/`. Keep that folder
private and remove saved keys before sharing an existing copy.

Open **Getting ready** to add a DeepSeek or OpenRouter API key. The provider
receives the extracted text and any reading preferences needed for the request.
Provider fees and API account limits apply. With a supported API key, you can
generate Expert and Non-expert companions for individual papers and collections
and ask questions about selected passages. Companion text uses Markdown and
renders mathematics in the browser. Literature search uses the public arXiv
catalogue. Image-only scans need a searchable text layer for AI reading.

ChatGPT and Claude subscriptions through their command-line apps, model web
research, proof-map generation, LaTeX/PDF companion exports and in-app updates
are available only through the corresponding upstream edition. The portable
reader makes tool-free API calls. No commands or LaTeX supplied by a model run
on the computer.

## Build from source

With Python 3.13 and uv on the build machine, run this from the repository root:

```text
python tools/build_windows_portable.py
```

The resulting `dist/unpacman-windows-portable-x64.zip` contains the runtime and
locked Windows dependencies. To check a built copy from Command Prompt, run
`"Start unpacman.cmd" --self-check` inside the extracted folder.

# Fisch Event Hub — Windows setup

Run **Update-And-Run.bat** for a source installation, or extract the complete Windows distribution and run **Install-SpaceGoat.cmd**. The executable is still named `SpaceGoatFisch.exe` for updater/installer compatibility. Do not copy the executable without its `_internal` directory.

The local desktop window selects a monitor and chat rectangle, configures Tesseract/RapidOCR/Hybrid, tests OCR, and starts/stops monitoring. The server publishes catches continuously while monitoring. There are no tournament or leaderboard controls.

Use the laptop LAN IP on the other computer: `http://LAPTOP-IP:8765/client`. The default host is `0.0.0.0`; that is a bind address, not a client URL. Allow inbound TCP 8765 (or your configured port) through Windows Firewall on the Private network profile. No internet or router forwarding is required for normal operation. Use one process/worker.

Source installations need Python 3.10 x64, the locked Python dependencies, and Tesseract with English data. The build includes OCR executables/models. Settings are in `%LOCALAPPDATA%\SpaceGoatFisch\event-hub.json`. Only capture settings migrate from the old configuration. Catch history is in memory and clears on server restart; clients distinguish restarts by session UUID.

See **README.md** for the event contract, API, SSE replay rules, CORS settings, diagnostics, configuration, test commands, build instructions and limitations. **OCR-Results.md** records both engines' results on the preserved chat fixture. `reference-client.html` can be served separately or opened locally with appropriate CORS configuration.

The bundled `fisch_catalog.json` is loaded into memory at startup. It is the primary vocabulary for species, rarity, mutations and attributes. Unknown words remain visible in catch JSON. Optional LLM fallback is disabled until you explicitly configure its endpoint/model and enable it in `event-hub.json`; see README.md. Restart after changing the catalog or fallback configuration.

# PhotonScript

Remote telescope orchestration for Jeremy's observatory: four agents plan imaging sessions, run and check the capture, move frames home and process them. Runs on the telescope PC over the tailnet. Public repo.

## Layout

- `photonscript/scheduler/`: seasonal target catalog, nightly session planning (astropy, astroplan), NINA Advanced Sequencer files, web UI and API on port 8100 (FastAPI, WebSocket updates).
- `photonscript/telescope_agent/`: runs on the Windows telescope PC; watches NINA (camera, mount, focuser, filter wheel, sequencer) and PHD2 guiding; rejects bad sub-frames (FWHM, HFR, eccentricity, tracking).
- `photonscript/librarian/`: catalogs frames and transfers validated ones home inside the daytime window, bandwidth-limited for Starlink.
- `photonscript/image_processor/`: stacking (Siril, optional PixInsight) and the progress feed.
- `photonscript/shared/`: models, config (pydantic-settings, `PS_` variables) and the message bus. `orchestrator.py` and `cli.py` (Typer) tie them together.
- `tests/`: one folder per agent plus shared models.

## Commands

- `pip install -e ".[dev]"`, then `cp config/example.env .env` and edit.
- `photonscript targets`, `photonscript plan`, `photonscript sequence`, `photonscript start --mode scheduler|telescope|librarian|processor`.
- `pytest` runs the tests.

## Rules (public repo)

- Never commit secrets, API keys, tailnet hostnames (`*.ts.net`), private IP addresses, the exact observatory coordinates or the site's name. Keep real values in `.env`; `config/example.env` holds only rounded placeholders.
- NINA sequences are generated, not hand-edited. Change the generator and its tests.
- Anything that moves the mount, opens or closes equipment, or deletes frames needs an explicit safety check and a dry-run path.
- Transfers stay inside the configured window and bandwidth cap.

## Related

- Queue (PS-n tickets): https://app.notion.com/p/1b27612990344fffb256ab192330f2a4
- AstroBin publishing and imaging-plan work happen in Cowork with the PhotonScript skills; this repo is the code.

## Workflow

- One branch per ticket, PR into `main`, Jeremy merges. Commits are authored as Jeremy Hitchcock <github@sleepzero.com>.
- Run `pytest` before opening a PR.

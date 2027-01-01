# snac-to-x

A small self-hosted bridge from a snac public RSS feed to your own X account. Python 3.10+, standard library only. No web server needed.

- Only original public ActivityPub Notes from the configured actor. Skips replies, boosts, unlisted/followers-only notes, content warnings and mentions. No backfill.
- Short text posts become native tweets; medium text posts become verbatim threads of up to three tweets; longer essays use only their canonical link. Media posts use an unedited excerpt and canonical link (no re-upload).
- A local SQLite record prevents repeated posts; the entire thread is reserved against daily and monthly caps before posting. Confirmed tweet IDs are recorded as each reply succeeds. Partial or ambiguous outcomes pause the bridge until resolved. A local daily and estimated monthly cap limits spending. Set a real spending cap in the X Developer Console as well (pricing can change).
- Read-only preview is the default deployment mode, and does not request anything from X.

## Run

Use a dedicated Unix service account and a private state directory. Set your HTTPS actor, RSS feed and X username. Example (replace these example values):

```sh
python3 bridge.py --actor https://social.example.org/me --feed https://social.example.org/me.rss \
  --state "$HOME/.local/state/snac-to-x" --username example preview --show-text
```

For all commands below, use the same global options before the command.

## OAuth 2.0

Create a dedicated app in the [X Developer Console](https://console.x.com/). Enable OAuth 2.0 user authentication with read and write permissions. Register the exact callback URL `http://localhost:8765/callback`; choose a native public client if available. Request only `tweet.read tweet.write users.read offline.access`. Set an X-side spending limit. API requests are billable; check [current pricing](https://docs.x.com/x-api/getting-started/pricing).

Run the command `authorize` interactively as the service user. Enter the OAuth client ID, and client secret only for a confidential client. Open the printed authorization link in your browser and authorize the expected account. The localhost page need not load: copy its entire callback URL to the terminal prompt (hidden input), never share it. The bridge checks the PKCE state, verifies the X username with /users/me, and stores tokens in a mode-0600 JSON file in the private state directory. It refreshes tokens on demand and does not log token responses. Authorization does not enable posting.

Run `arm` once when ready to start. Only publications after that timestamp are eligible. Then invoke `live` on a systemd timer or cron, e.g. every five minutes. `status` lists delivery records without credentials. If a write outcome is uncertain, inspect your actual X timeline before using `resolve NOTE_ID posted --x-id X_POST_ID` or `resolve NOTE_ID skipped`. The bridge never retries pending writes automatically.

Install the supplied systemd example after adjusting actor, feed, state and username in the service file. It starts in preview mode; change the final argument to live only after authorizing and arming. To stop instantly, disable the timer and stop the service. Revoke the app on X if desired. Back up the private state securely, never the tokens in version control. If you lose the state, reinitialize only for future posts; do not backfill.

## Caveats

RSS is finite; a lengthy outage or a burst exceeding the feed window could miss posts. A conservative character-length approximation can split text earlier than X technically requires. Thread parts count individually toward both caps; the bridge won't begin a thread that cannot fit today's remaining cap. If a thread is partial or ambiguous, inspect all confirmed IDs in status and the timeline; resolve manually, without automatic replay. No cross-platform edits/deletes or reply threading. The on-host budget is an estimate at $0.015 for plain text / $0.20 for URL-like posts, and is not a substitute for an X-side limit. A link in a short post is also URL-priced. No posting of private material, and old posts are deliberately excluded. X's [automation rules](https://help.x.com/en/rules-and-policies/x-automation) apply.

## Test

```sh
python3 -m unittest -v
```

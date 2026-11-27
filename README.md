# gphotos-albums-to-immich

Recreate your Google Photos albums in [Immich](https://immich.app) without re-uploading anything.

If Immich already has a copy of your Google Photos library (from the Immich phone app, a Takeout import or anything else), your Google *albums* still don't come across. This small web app fixes that:

1. Type an album name.
2. Pick the photos in Google's own photo picker.
3. The app finds the same photos already in your Immich library and adds them to an Immich album with that name.

Nothing is downloaded or uploaded, so there are no duplicates and no lower-quality copies.

## Why it works this way

On 31 March 2025 Google stopped letting third-party apps read your Google Photos library or albums through its API. The only supported route left is the **Google Photos Picker API**, where you choose photos by hand in a Google window and the app receives just those. That's why this is a "pick, then file" tool rather than something that syncs automatically. Nothing can watch your Google albums any more.

## How matching works

1. **Filename and capture time**: the same filename (ignoring the extension, Pixel's `.MP` suffix and Google's `~2`-style duplicate suffixes), with capture times within 14 hours of each other. The window allows for photos whose EXIF has no timezone. If several match, the closest time wins.
2. **Capture time only** (fallback): exactly one Immich photo or video taken within ±2 seconds. These are flagged in the preview so you can check them.

You always see a preview first: how many matched, which matched on time alone, and which weren't found. Nothing is filed until you click **Add**. Re-running an album is safe, because photos already in it are skipped.

## What you need

- Immich, and an API key for the Immich user whose library you're filing.
- A Google Cloud project. It's free, but you need your own one; see below.
- An HTTPS address for the app. Google will only send sign-ins back to `https://` addresses (or `localhost`), so put it behind a reverse proxy: Nginx Proxy Manager, Caddy, Traefik, Cloudflare Tunnel, a VPS, or whatever you already use.
- Docker.

## Setup

### 1. Google Cloud

In a new or existing project:

1. **APIs & Services → Library**: enable the **Photos Picker API**. You don't need the "Photos Library API"; it can no longer see albums you didn't create through it.
2. **Google Auth Platform → Data access**: add the scope `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`, then click **Save**.
3. **Google Auth Platform → Audience**: if the app is in **Testing**, add your Google account under **Test users**.
4. **Google Auth Platform → Clients → Create client → Web application**. Add the authorised redirect URI `https://<your-domain>/oauth/callback`, then copy the Client ID and secret. The new console only shows the secret once.

On first sign-in Google will warn that the app isn't verified. Click **Advanced → Go to …**. That's expected for a personal app.

> **If your project already handles sign-in for Immich and is published "In production":** adding the photos scope there sometimes gives Google's generic "Something went wrong" page. If that happens, create a separate project in **Testing** mode just for this app rather than switching your Immich project to Testing, which would lock other users out of Immich.

### 2. Immich API key

In Immich, go to **Account Settings → API Keys → New API Key**. It needs `asset.read`, `album.read`, `album.create` and `albumAsset.create`, or "All". The app can only see photos owned by the key's user, and creates albums as that user.

### 3. Run it

```bash
mkdir gphotos-albums-to-immich && cd gphotos-albums-to-immich
curl -O https://raw.githubusercontent.com/loafwatch/gphotos-albums-to-immich/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/loafwatch/gphotos-albums-to-immich/main/.env.example
nano .env            # fill in the values
docker compose up -d
curl http://localhost:8095/healthz    # should print: ok
```

`.env` values:

| Variable | What it is |
|---|---|
| `BASE_URL` | The public HTTPS address of the app, e.g. `https://albums.example.com`, with no trailing slash. It must match the redirect URI in Google minus `/oauth/callback`. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | From step 1 |
| `ALLOWED_EMAILS` | Google accounts allowed to sign in, comma-separated |
| `IMMICH_URL` | How the app reaches Immich, e.g. `http://192.168.1.10:2283` |
| `IMMICH_API_KEY` | From step 2 |
| `SECRET_KEY` | Random string for signing cookies: `openssl rand -hex 32`. Avoid `$` and `#`, which Docker's `.env` parsing mangles. |

To build the image yourself instead of pulling it, swap `image:` for `build: .` in `docker-compose.yml`, clone the repo, and run `docker compose up -d --build`.

### 4. Reverse proxy

Point your HTTPS domain at port `8095`. WebSockets aren't needed. A longer read timeout (e.g. `proxy_read_timeout 300s;`) helps with very large albums.

Only accounts in `ALLOWED_EMAILS` can sign in, but it's still worth adding something in front of it: mTLS client certificates, a VPN, or your proxy's access lists.

## Using it

1. Open your domain and sign in with Google.
2. Type the album name. Existing Immich albums autocomplete, so you can add to one.
3. Click **Pick photos**. In the Google window, open your album, select everything (click the first photo, then Shift-click the last), and click **Done**.
4. Check the preview, then click **Add**.

You can pick up to 2,000 items at a time, which is the picker's limit.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Browser `ERR_TIMED_OUT` | The proxy can't reach the app. If the proxy reaches your server over **Tailscale with ACLs/grants**, make sure port 8095 is allowed for the proxy's tag. |
| `Error 400: invalid_request` | `BASE_URL` isn't a valid public HTTPS address (check for a typo in the domain or `http://`). |
| `Error 400: redirect_uri_mismatch` | The redirect URI in Google Cloud doesn't exactly match `BASE_URL` + `/oauth/callback`, or it was added to a different OAuth client. Changes can take a few minutes to apply. |
| Google "Something went wrong" after the warning | Try a private window with one Google account. Otherwise see the note on production projects above. |
| "isn't allowed to use this app" | The account isn't in `ALLOWED_EMAILS`. |
| Photos listed as "Not found" | They're not in that Immich user's library, or they're in Immich's trash or archive. |

`docker logs gphotos-albums-to-immich` shows every request.

## Limits

- **One album at a time, by hand.** The picker returns photos, not album names, which is why you type the name.
- **It only finds photos owned by the API key's user.** Photos in someone else's Immich account, or shared to you, won't match.
- **Sign-in lasts about an hour.** Google's access token expires, and restarting the container also signs you out.

## Licence

MIT

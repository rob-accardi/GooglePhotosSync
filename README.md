# GooglePhotosSync

Compares a Google Photos library with photos and videos stored on your computer.
Finds items missing from either side, duplicates, and differences in details
(dates, descriptions, size), and can copy details from Google Photos into local files.

Reads Google Photos through an automated browser using your own login.
No Google API or OAuth is used.

See [requirements.md](requirements.md) for the full feature list.

## Windows only

The app reads and writes the details of local photos and videos (length, format, "Media created",
title and so on) through the Windows Property System, the same file properties Windows Explorer shows.
So it only runs on Windows.

## Use at your own risk

- This project is not made, endorsed or supported by Google.
- It reads Google Photos through undocumented internal web endpoints and an
  automated browser. Using it may go against Google's Terms of Service.
- Google may rate-limit, suspend or block an account that uses it, and could
  change its website at any time so that the app stops working.
- You alone are responsible for how you use it. Consider trying it on an account
  you could afford to lose access to, and keep your own backups.
- The app asks you to accept these risks the first time you open it.

The software is provided "as is", without warranty of any kind. See [LICENSE](LICENSE).

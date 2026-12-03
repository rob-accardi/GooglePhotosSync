# Requirements for the Python rewrite

Based on my old C# VideoScraper project (videos only), which became defunct after Google crippled the Photos Library API and forced us to use the Picker API. The rewrite covers photos and videos.

## 1. Read Google Photos library
- 1.1 List every item in the library.
- 1.2 For each item, save: file name, description, date taken, duration, file size, whether it takes up storage space, and a link to open it on the website.
- 1.3 List all albums with title and item count, and record which items are in each album.
- 1.4 On each run, add new items, update changed ones, and remove items or albums that no longer exist on Google.
- 1.5 Keep data separate per Google account, so more than one account can be stored.

## 2. Read local folders
- 2.1 Scan a chosen folder and all its subfolders for media files.
- 2.2 For each file, save: full path, folder, file name, size, last-modified time, duration, codec (e.g. HEVC, AVC), date created and description (both read from the file's embedded details).
- 2.3 Only re-read a file's details if it's new, has changed since the last scan, or is missing details. Have an option to re-read everything.
- 2.4 Remove database entries for files or folders that no longer exist.
- 2.5 Different folder settings per computer, and records tagged with the computer and user they came from.

## 3. Match Google items to local files
- 3.1 Treat a Google item and a local file as the same if the file name matches (ignoring upper/lower case) and the duration is within about 2 seconds.

## 4. Reports
- 4.1 On Google but not on the computer, with likely matches suggested (same name but different length, similar name, or different file extension).
  - 4.1.1 Add the items missing from the computer to Google Photos albums, then give a link to each album so the user can download it as a zip (or have the app's browser download it). Split the items so each album stays under Google's 20,000-item limit and a manageable zip size. Reuse the same albums each time, emptying them first after asking. These are the app's only changes to the Google account; the items themselves aren't touched.
- 4.2 On the computer but not on Google, with the same kinds of suggestions.
- 4.3 Matched pairs whose size, duration or date differ (e.g. a copy that was re-encoded).
- 4.4 Matched pairs where only one side has a description.
- 4.5 Duplicates on Google: same name, or a different name with the same duration and date.
- 4.6 Items that are in more than one album.
- 4.7 Storage: which Google items take up space, largest first, and total space saved by items that don't.
- 4.8 Local videos not yet in HEVC, largest first, showing whether the Google copy takes up space (to know which are safe to re-encode).
- 4.9 Local files missing a date or description, with some folders excluded.

## 5. Copy details from Google to local files
- 5.1 For matched pairs, write Google's description and date taken into the local file's embedded details. Choose which of those fields to copy.
- 5.2 Skip a field if both sides already match or Google has no value.
- 5.3 Re-read the file afterwards and update the database.

## 5a. Delete items
- 5a.1 Delete an item from both Google Photos and the computer in one step: the Google item and its paired local file(s).

## 6. Automated Google Photos access
- 6.1 Scrape Google Photos through an automated browser (Playwright) with a saved login. No Google API or OAuth.

## 7. Web frontend
- 7.1 Start a Google scrape or a local folder scan, and show progress while it runs.
- 7.2 Show each report from section 4 as a table you can sort and filter.
- 7.3 For each item, show a thumbnail, a link that opens it in Google Photos, and the local file path.
- 7.4 Show a matched Google item and local file side by side.
- 7.5 Before copying details from Google to local files (section 5), show what will change and let the user approve it.
- 7.6 Settings page for folders to scan and folders to leave out of reports.
- 7.7 Runs on the user's own computer, since it needs local files and the browser login.

## Open questions
- How to match photos, since they have no duration (e.g. name plus date taken, or name plus size).

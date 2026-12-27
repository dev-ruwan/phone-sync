# Phone Sync

Two-way media sync between this PC and an Android phone over USB.
For Windows 10 and 11. Double-click **Phone Sync.exe** to open it. If you downloaded the source,
run `python app.py`, or build the exe first (see [Changing the code](#changing-the-code)).

- **Sync PC to Phone** and **Sync Phone to PC** list the differences by folder. Choose an
  action for a whole folder or a single file, then press Sync.
- **Gallery** shows the photos, videos and audio in your paired PC folders. It works without the phone.
- **Similar photos** finds photos that look alike, such as resized or compressed copies.
- **Similar videos** does the same for videos.
- **Duplicate photos** and **Duplicate videos** find identical files on this PC and move the extra
  copies to the Recycle Bin.
- **Folders** holds the folder pairs, and PC-only folders that are never copied to the phone but can
  be scanned for duplicate and similar files. Press **Pair** on one to
  start syncing it with the phone.
- **Settings** has Start with Windows, automatic copying and Quit.

## First time

1. On the phone, open Settings > About phone and tap **Build number** seven times
   (on Xiaomi/Redmi, tap **MIUI version** or **OS version**).
2. Search Settings for **USB debugging** and turn it on.
3. Connect the cable, unlock the phone and tap **Allow**.
4. In Phone Sync, open **Folders**, press **Add pair** and choose a PC folder and a phone folder.
   **New folder** creates one on the phone, inside the folder you have open.
   To pair several folders at once, choose a PC folder that contains them, tick **Choose child
   folders**, and choose a phone parent folder. Matching folders are created on the phone.

## What it does

| Situation | Result |
|---|---|
| New or edited on one side | Copied to the other side when you press Sync |
| Deleted from the PC | Asks: delete from phone, copy back to PC, or keep on phone only |
| Deleted from the phone | Asks: copy back to phone, delete from PC, or keep on PC only |
| Different file with the same name | Asks: keep both, or use one side |

- The first sync never treats a file as deleted. It only copies.
- Files deleted from the phone are deleted permanently. Files deleted from the PC go to the Recycle Bin.
- Moving or renaming a file counts as one deletion and one new file.
- Files with the same name and size are treated as the same file on the first sync.
- Hidden files and folders are ignored.

## Duplicate photos and videos

- Two separate pages, each with its own scan and results. They work without the phone.
- Each scan page has ticks for the paired PC folders and for each PC-only folder.
- Finds files with exactly the same contents, even if the names differ. Resized, edited or
  recompressed versions are different files and are not listed.
- `.ts` videos are not scanned, because that ending is also used for program code.
- Extra copies in the same folder are selected for you. For copies in different folders you choose.
- **Folders to clear** is a list you can fill in. Copies in those folders are selected to remove on
  both duplicate pages. On the similar pages, press **Select their copies** to use the list.
- One copy is always kept, and each file is compared again just before it is removed.
- A file that the drive's Recycle Bin can't hold is left alone, never deleted permanently.
- If a removed copy was synced, the next check lists it under "Deleted from the PC" and asks what
  to do on the phone. If its folder pair was never checked, the phone's copy counts as new instead.
- The keyboard works here and on the similar pages: arrow keys move, **Space** selects or clears a
  file, **K** keeps only that one, **Enter** views it, **Page Down** goes to the next set and
  **Delete** opens Clean up. Space and K also work while viewing a file.

## Similar photos

- Compares the pictures, not the names or file contents. It finds resized, compressed, converted
  and renamed copies. **Similar pictures** also finds burst shots and light edits.
- Nothing is selected for you, because photos that look alike can still be different photos.
- The first scan reads every photo. The results are saved in `data/looks.db`, so later scans only
  read new or changed photos. That file can be deleted safely.
- A copy that was turned, mirrored or cropped a lot is not found. Plain pictures, such as a blank
  page, are not compared. HEIC and raw photos need Windows support for that format.

## Similar videos

- Compares the length, the shape and pictures from six points in each video. It finds resized,
  compressed, converted and renamed copies. Trimmed or edited copies are not found.
- Nothing is selected for you. Sound is not compared, so check copies that may have different audio.
- Results are saved in `data/clips.db`, which can be deleted safely. Videos must be in a format
  Windows can play.

## Requirements

ADB from Google's platform-tools. It is found automatically in the Android SDK, or put the
`platform-tools` folder next to `Phone Sync.exe`.

Settings, sync records and history are in the `data` folder next to the exe. Keep them together:
without `data`, the app can't tell a deleted file from a new one. If you move the folder, turn
"Start with Windows" off and on.

## Changing the code

Edit the `.py` files or `index.html`, then run `build.ps1` (needs Python 3.12+ and
`pip install pyinstaller`). To try changes without building, run `python app.py`.

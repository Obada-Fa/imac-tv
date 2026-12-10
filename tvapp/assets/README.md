# TV Home assets

`preview-*.png` are generated placeholder artwork for the launcher preview only.
Live recommendation cards should use image paths supplied by the local feed adapter.

The app marks are the original upstream app icons:
- Stremio: https://github.com/Stremio/stremio-shell/blob/master/images/stremio.svg
- VacuumTube: https://github.com/shy1132/VacuumTube/blob/main/assets/icon.svg
- VLC: loaded from the installed desktop icon theme (`vlc` / `org.videolan.VLC`) so the installed app's own icon is used.

`shapes.json` is a retained collection of legacy doodle drawings; ambient Home no longer uses it.
They are drawings from Google's Quick, Draw! dataset, https://github.com/googlecreativelab/quickdraw-dataset
(Creative Commons Attribution 4.0, https://creativecommons.org/licenses/by/4.0/), reduced to a few dozen points
each by `scripts/build-shapes.py`. Please keep this attribution if you redistribute the file.

Wallpaper modes (`retro/`, `astro/`, `topographic/`) ship their pictures with a `credits.json` per folder: name,
credit and, for photos, the source page (`url`). The pictures are copied once into each mode's library on the TV,
where they can be paused, renamed or removed. The Retro photos come from Wikimedia Commons under the licence named
in each credit (CC BY or CC BY-SA, see https://creativecommons.org/licenses/), cropped to 16:9 and resized to at
most 3840 px wide; those changed copies are shared under the same licence as their originals. `stripe-wall.jpg`
and `neon-diamond-grid.jpg` (Unsplash) were cropped to 16:9 from portrait originals. Pictures credited
"Nexus TV · Original artwork" are drawn by `scripts/make-retro-seed.py` and `scripts/make-topographic.py`.

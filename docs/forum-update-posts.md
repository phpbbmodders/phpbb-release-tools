# BBCode update posts and screenshot galleries

Every build that is published or replaced gets an update post, a small refresh
of a rolling `-dev` release included. On every board where the extension has a
development topic, edit the first post and add the update as a new reply. An
answer to one member's question doesn't replace the update post. Prepare the
draft and the gallery before the download is replaced.

Prepare the BBCode update draft and its dated screenshot gallery together.
Canonical post drafts live in `repo-releases/<repository>/`, named
`<repository>-update-post.bbcode.txt`.

## Dated screenshot folder

For every update post that includes screenshots, create
`docs/update/YYYY-MM-DD/` in the extension repository. Use the date of the
update being prepared, rather than moving images from earlier updates. For a
second update on the same day, add `-2` to the folder name.

Include only the two or three screenshots needed to show the recent changes.
Keep full-resolution originals; use clear, descriptive filenames. The main
gallery is refreshed in the same change; see below.

Every dated folder must contain its own `README.md`, prepared in the same
change as the images and BBCode draft. The README must have:

- A project-specific heading and human-readable update date (`MM/DD/YYYY`).
- A short caption explaining the recent change shown in each screenshot.
- A thumbnail for every image, linked to the full-size file with a relative link.
- An HTML `<img>` with useful `alt` text and explicit `width` and `height`
  attributes preserving the source aspect ratio. Use a display width of 640
  pixels unless the project has an established alternative; do not resize the
  original files to achieve that display size.

For example:

```markdown
# Project update screenshots — 10/18/2026

A short caption describing the change shown here.

[<img src="changed-feature.png" width="640" height="450" alt="A short description of the changed feature." />](changed-feature.png)
```

Calculate the height from the actual image dimensions; the example's height
is not a fixed value for other images.

## Main screenshot gallery

Every extension repository has a main screenshot gallery that shows the
extension as it is now, alongside the dated update folders:

- Full-size images in `docs/images/screenshots/`, taken with
  `phpbb-test-board/screenshots.py`.
- `docs/images/screenshots/README.md` with a caption and a linked 640-pixel
  `<img>` thumbnail for every image, in the same format as a dated folder.
- Three or four of those images as linked thumbnails in the main `README.md`,
  with a link to the gallery README.

A repository without one gets one the next time it is updated or released.
Every update that changes what a screenshot shows also retakes that
screenshot in `docs/images/screenshots/`, and adds images for new features,
in the same change as the dated folder. The dated folder keeps that update's
images as they were; the main gallery shows the current state.

The development topic's first post (the announcement) links only the main
gallery README. Each dated gallery belongs only to its own update post; do not
link dated galleries from the announcement.

Exclude `docs/` from extension ZIPs with `export-ignore`.

## Link the BBCode post to the dated gallery

Use stock BBCode. Put the update version first, followed by the download or
release link and source commit, then concise sections explaining the changes.
Use the images in the dated folder for the post's screenshot URLs and include
a link to that folder's `README.md`. A link to the full screenshot gallery may
also be included, but does not replace the dated gallery link.

```bbcode
[b]Screenshots[/b]
[img]https://raw.githubusercontent.com/OWNER/REPOSITORY/main/docs/update/YYYY-MM-DD/changed-feature.png[/img]

[url=https://github.com/OWNER/REPOSITORY/blob/main/docs/update/YYYY-MM-DD/README.md]Screenshots for this update[/url]
```

Before finishing preparation, verify that every post image exists in the
dated folder, every image appears in its README, and every thumbnail link,
caption, dimension and BBCode URL matches. Include the README when exporting
the dated screenshot set for review.

Publication remains a separate approval step: preparing the files does not
post the announcement, merge source changes, or refresh a rolling release.

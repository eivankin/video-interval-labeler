# Video Interval Labeler
## Motivation
I checked a few video labeling tools on GitHub & online, but most of them were focused on other tasks like object detection and provided minimal support for precise interval (span) labeling. 
So I vibe-coded this small tool to annotate short events (like stuttering) on relatively short (~1-2 minutes) videos as a helper tool for the [other project](https://github.com/eivankin/video-stuttering-detection).

## Known bugs/problems
* Player having more frames than detected by OpenCV, but it does not prevent labeling such "out of bound frames".
* Not having fields for video metadata like info about the subject on the video, now I just use a special label class to store extra data in its "notes" field.

## Technical stuff
This is a Qt desktop app.
This project uses uv, so you can just clone the repo and run `uv run main.py` to start the app.

## Screenshot
[TO BE ADDED]

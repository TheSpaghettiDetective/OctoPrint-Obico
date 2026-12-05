#!/bin/bash
# Test printer only: the one place it differs from a real printer.
#
# This VM has no camera and no video encoding hardware. On a real printer
# the plugin asks ffmpeg for a hardware H.264 encoder (h264_omx, then
# h264_v4l2m2m) and, if one works, encodes the camera into H.264. Here both
# fail, so without this script the printer could only stream JPEG.
#
# This script sits in front of Debian's ffmpeg and only changes the calls
# that ask for h264_v4l2m2m:
# - The plugin's check with its own test video gets the software encoder,
#   so the check passes and the plugin picks H.264.
# - The stream from the camera is replaced by a ready-made H.264 video
#   (640x480, 10 frames per second), sent unchanged to the same place, as
#   the test printer did before the plugin ran its own Janus. It loops the
#   way it did then: a list that names the video over and over (about 76
#   days of it). Looping with -stream_loop instead stops the video after
#   the first pass, because the bitstream filters end with the file.
VIDEO_LIST=/opt/test-printer/list.txt

args=("$@")
input=""
asks_for_hw_encoder=0
for ((i = 0; i < ${#args[@]}; i++)); do
  [ "${args[i]}" = "-i" ] && input="${args[i+1]}"
  [ "${args[i]}" = "h264_v4l2m2m" ] && asks_for_hw_encoder=1
done

if [ "$asks_for_hw_encoder" = 0 ]; then
  exec /usr/bin/ffmpeg "$@"
fi

case "$input" in
  *://*)
    exec /usr/bin/ffmpeg -loglevel error -f concat -re -i "$VIDEO_LIST" -c copy -bsf:v h264_mp4toannexb,dump_extra -an -f rtp "${args[-1]}"
    ;;
  *)
    exec /usr/bin/ffmpeg "${@/#h264_v4l2m2m/libx264}"
    ;;
esac

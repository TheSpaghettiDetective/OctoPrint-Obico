#!/bin/bash
# Test printer only: the one place it differs from a real printer.
#
# On a real printer the plugin asks ffmpeg for a hardware H.264 encoder
# (h264_omx, then h264_v4l2m2m) and streams H.264 if one works, JPEG if
# not. This VM has no video encoding hardware, so both fail and the printer
# would only ever stream JPEG. This script sits in front of Debian's ffmpeg
# and answers the request for h264_v4l2m2m with the software encoder, in the
# H.264 profile Janus is configured for (constrained baseline, level 3.1).
# Everything else the plugin does is unchanged.
args=()
for a in "$@"; do
  if [ "$a" = "h264_v4l2m2m" ]; then
    args+=(libx264 -preset ultrafast -tune zerolatency -profile:v baseline -level 3.1 -g 30)
  else
    args+=("$a")
  fi
done
exec /usr/bin/ffmpeg "${args[@]}"

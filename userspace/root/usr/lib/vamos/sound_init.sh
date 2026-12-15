#!/bin/bash

# The speaker is on the Panda: the Dragon sends I2S audio and the Panda firmware drives the amplifier.
# A Panda that lost its heartbeat while the Dragon was off (power-off, EDL) stays in deep sleep and plays
# nothing. Reset it once at boot, as a program's Panda daemon does at its start. VamOS never talks to the Panda.
/usr/bin/vamos-hardware panda-reset || echo "Panda reset failed; the speaker may stay silent until a program resets it"

echo "waiting for Dragon sound card to come online"
while [ ! -e /dev/snd/controlC0 ]; do
  sleep 0.01
done
echo "Dragon sound card online"

chgrp audio /dev/snd/*
chmod 660 /dev/snd/*

while ! amixer -D hw:0 controls 2>/dev/null | \
    grep -q "RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1"; do
  sleep 0.05
done
echo "Dragon AUX and Panda playback controls ready"

# Keep both physical outputs described by the kernel/topology. Panda remains
# the compatibility default; writing "aux" to /data/vamos/audio-output
# selects the Dragon headphone output on the next service start.
audio_output="$(cat /data/vamos/audio-output 2>/dev/null || true)"
if [ "$audio_output" = "aux" ]; then
  route_cmds='cset name="PRIMARY_MI2S_RX Audio Mixer MultiMedia1" 0
cset name="RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1" 1'
else
  route_cmds='cset name="RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia1" 0
cset name="PRIMARY_MI2S_RX Audio Mixer MultiMedia1" 1'
fi

# Apply all mixer controls in one amixer invocation (upstream Dragon Q6A UCM settings).
amixer -q -D hw:0 -s <<EOF
$route_cmds
cset name="HPHL_RDAC Switch" 1
cset name="HPHR_RDAC Switch" 1
cset name="HPHL Switch" 1
cset name="HPHR Switch" 1
cset name="HPHR_COMP Switch" 0
cset name="HPHL_COMP Switch" 0
cset name="CLSH Switch" 1
cset name="LO Switch" 1
cset name="RX HPH Mode" CLS_H_LOHIFI
cset name="RX_HPH PWR Mode" LOHIFI
cset name="RX_MACRO RX0 MUX" AIF1_PB
cset name="RX_MACRO RX1 MUX" AIF1_PB
cset name="RX INT0_1 MIX1 INP0" RX0
cset name="RX INT1_1 MIX1 INP0" RX1
cset name="RX INT0 DEM MUX" CLSH_DSM_OUT
cset name="RX INT1 DEM MUX" CLSH_DSM_OUT
cset name="MultiMedia3 Mixer PRIMARY_MI2S_TX" 1
EOF

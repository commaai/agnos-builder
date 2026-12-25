#!/bin/bash
# Announces ssh on the local network

# e.g. tici, tizi, mici
RAW_MODEL=$(tr -d '\0' < /sys/firmware/devicetree/base/model)
MODEL=$(echo "$RAW_MODEL" | sed 's/comma //g' | awk '{print $1}')
[ -z "$MODEL" ] && MODEL="unknown"

ALIAS_FILE="/data/params/d/ApiCache_Device"
ALIAS=$(jq -e -r '.alias // empty' "$ALIAS_FILE" 2>/dev/null | grep -E '\S' || echo "$RAW_MODEL")
ALIAS=$(jq -nr --arg alias "$ALIAS" '$alias | gsub("[[:cntrl:]]"; "") | @html')  # it can have & or < in it

# /etc/avahi/services/ssh.service is a link to this
cat > /run/avahi-ssh.service <<EOF
<service-group>
  <name>comma SSH - $MODEL - [$(hostname)]</name>
  <service>
    <type>_ssh._tcp</type>
    <port>22</port>
    <txt-record>vendor=comma</txt-record>
    <txt-record>device=comma</txt-record>
    <txt-record>model=$MODEL</txt-record>
    <txt-record>alias=$ALIAS</txt-record>
  </service>
</service-group>
EOF

# in a chroot it couldn't follow the link
exec avahi-daemon --no-chroot

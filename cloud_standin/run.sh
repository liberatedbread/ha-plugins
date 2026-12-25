#!/usr/bin/with-contenv sh
cd /opt/cloud_standin || exit 1
exec python3 -m cloud_standin

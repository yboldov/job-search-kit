#!/bin/sh
# Run once as root on the server with the project in /opt/job-search (change the paths if yours differ).
# Then add to the jobtracker service in your compose file:
#   environment: JOB_SEARCH_LETTER_QUEUE: /letters
#   volumes:     - /var/lib/jobtracker/letters:/letters
# and run: docker compose up -d jobtracker
set -eu
install -d -m 755 -o root -g root /var/lib/jobtracker
install -d -m 700 -o 1000 -g 1000 /var/lib/jobtracker/letters
src=/opt/job-search/deploy
install -m 644 "$src/cover-letter.path" "$src/cover-letter.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cover-letter.path

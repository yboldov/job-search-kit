#!/bin/sh
# Run once as root on the server after the PR is merged and git-sync has pulled main to /opt/sites/Job-Search.
# Then add to the jobtracker service in /srv/services/compose.yml:
#   environment: JOB_SEARCH_LETTER_QUEUE: /letters
#   volumes:     - /var/lib/jobtracker/letters:/letters
# and run: docker compose -f /srv/services/compose.yml up -d jobtracker
set -eu
install -d -m 755 -o root -g root /var/lib/jobtracker
install -d -m 700 -o 1000 -g 1000 /var/lib/jobtracker/letters
src=/opt/sites/Job-Search/deploy
install -m 644 "$src/cover-letter.path" "$src/cover-letter.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cover-letter.path

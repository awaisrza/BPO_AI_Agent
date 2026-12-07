#!/usr/bin/env bash
# After dashboard Test dial: make the test lead dialable (READY) and drop stale hopper rows.
# Usage on ViciDial server:
#   bash fix_test_hopper.sh test_cam 92 3142222318
set -euo pipefail

CAMP="${1:-test_cam}"
PCODE="${2:-92}"
PNUM="${3:-3142222318}"

M="${MYSQL_CMD:-mysql -u cron -p1234 asterisk}"

echo "=== fix hopper campaign=$CAMP target=+${PCODE}${PNUM} ==="

LEAD_ID="$($M -N -e "SELECT lead_id FROM vicidial_list WHERE phone_code='${PCODE}' AND phone_number='${PNUM}' ORDER BY lead_id DESC LIMIT 1;")"
if [ -z "$LEAD_ID" ]; then
  echo "ERROR: no lead in vicidial_list — run dashboard Test dial first."
  exit 1
fi
echo "lead_id=$LEAD_ID"

$M <<SQL
DELETE h FROM vicidial_hopper h
INNER JOIN vicidial_list l ON h.lead_id = l.lead_id
WHERE h.campaign_id = '${CAMP}'
  AND NOT (l.phone_code = '${PCODE}' AND l.phone_number = '${PNUM}');

DELETE FROM vicidial_hopper WHERE campaign_id = '${CAMP}' AND lead_id <> ${LEAD_ID};

INSERT INTO vicidial_hopper (lead_id, campaign_id, status, priority, source)
SELECT ${LEAD_ID}, '${CAMP}', 'READY', 99, 'MANUAL'
FROM DUAL
WHERE NOT EXISTS (
  SELECT 1 FROM vicidial_hopper WHERE campaign_id = '${CAMP}' AND lead_id = ${LEAD_ID}
);

UPDATE vicidial_hopper SET status = 'READY', priority = 99
WHERE campaign_id = '${CAMP}' AND lead_id = ${LEAD_ID};

UPDATE vicidial_list SET
  status = 'NEW', called_count = 0, called_since_last_reset = 'N', campaign_id = '${CAMP}'
WHERE lead_id = ${LEAD_ID};
SQL

echo "Hopper now:"
$M -e "
SELECT h.status, h.priority, l.phone_code, l.phone_number, h.lead_id
FROM vicidial_hopper h
JOIN vicidial_list l ON h.lead_id = l.lead_id
WHERE h.campaign_id = '${CAMP}';"

echo "Wait 30-60s for auto-dial. Check vicidial_auto_calls for ${PNUM}."

#!/data/data/com.termux/files/usr/bin/sh
# Termux day note (put in ~/.shortcuts/). Edit a temporary note and save only
# the filled lines; "#" lines are prompts. Import with import_notes.py.
file="$HOME/weather-notes.txt"
now=$(date '+%Y-%m-%d %H:%M %z')
storm=$(date -u -d "@$(( $(date +%s) - 43200 ))" +%Y-%m-%d)
draft=$(mktemp) || exit 1

cat > "$draft" <<EOF
# storm day $storm (12Z to 12Z)
# heard / saw / not heard?  direction?  time, if not now?
# rain, wind, damage?  what do you expect?
d-1: 
d1: 
d2: 
d3: 
d4: 
d5: 
d6: 
d7: 
d8: 
EOF
nano +5,5 "$draft"

# keep lines that are not prompts and not empty headers
body=$(grep -v -e '^#' -e '^d-\{0,1\}[0-9]: *$' -e '^ *$' "$draft")
if [ -n "$body" ]; then
    printf '\n## %s | storm day %s\n%s\n' "$now" "$storm" "$body" >> "$file"
    echo "saved to $file"
else
    echo "nothing to save"
fi
rm -f "$draft"

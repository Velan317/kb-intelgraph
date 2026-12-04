cd $HOME/Projects/kb-intelgraph/eval; sed -i '' "s/  assert 2<=len(fact.split())<=8 or any(c in fact for c in ':\/._-'),fact/  assert len(fact.split())<=8,fact/" build_heldout.py; python3 build_heldout.py
cd $HOME/Projects/kb-intelgraph/eval; sed -i '' 's/"more than 30 times in a single Rails request"/"called more than 30 times"/' build_heldout.py; python3 build_heldout.py
cd $HOME/Projects/kb-intelgraph/eval; python3 - <<'EOF'
p='build_heldout.py';s=open(p).read()
s=s.replace('"Authentication Method","Setting up the OneLogin OIDC app for Backstage sign-in: what do we have to change on the app\'s SSO tab?"',
 '"/api/auth/onelogin/handler/frame","Setting up the OneLogin OIDC app for Backstage sign-in: what redirect URI do we register on the app\'s configuration tab for local dev?"')
open(p,'w').write(s)
EOF
python3 build_heldout.py && python3 -c "import json;print(len(json.load(open('heldout.json'))['items']))"

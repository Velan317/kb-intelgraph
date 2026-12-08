#!/bin/zsh
# Assemble the Databricks Apps source folder: dist/kb-service (app + kb package + intelgraph query side + policy).
# Then: databricks sync dist/kb-service /Workspace/<path>/kb-service && databricks apps deploy kb-service --source-code-path ...
set -e
here=${0:a:h}; repo=${here:h:h}; ig=${INTELGRAPH_SRC:-${repo:h}/intelgraph/src/intelgraph}
out=$here/dist/kb-service
rm -rf $out && mkdir -p $out/intelgraph $out/data $out/jobs
cp $here/kb-service/{app.py,app.yaml,requirements.txt} $out/
rsync -a --exclude __pycache__ $repo/src/kb $out/
cp $ig/{__init__.py,store.py,query.py,locate.py,ui.py,owners.py,code.py,cards.py,link.py,embed.py,gitlog.py} $out/intelgraph/   # query side + the map page: stdlib, no Graphify
mkdir -p $out/intelgraph/static && cp $ig/static/{index.html,app.js,app.css,panel.js,force-graph.min.js} $out/intelgraph/static/
cp $repo/data/zerotrust_policy.json $out/data/
cp $here/jobs/*.py $out/jobs/
printf '__pycache__/\n*.pyc\n.env\n' > $out/.gitignore
big=$(find $out -type f -size +10M)
[[ -z $big ]] || { echo "files over the 10 MB Apps limit: $big"; exit 1; }
py311=$(uv python find 3.11 2>/dev/null || true)
[[ -n $py311 ]] || { echo "Python 3.11 (the Apps runtime) not found: uv python install 3.11"; exit 1; }
$py311 -m compileall -q $out >/dev/null
(cd $out && $py311 -c "import intelgraph.ui")  # the map's modules are copied by name above: a missing one fails here, not on the app
(cd $out && $py311 -c "import kb.ops_checks")  # the job scripts import it by name; stdlib only
echo "compiles and the map imports on $($py311 --version)"
# The job's graph build needs the full intelgraph package (with Graphify): a wheel it installs.
rm -rf $here/dist/intelgraph-wheel && (cd ${ig:h:h} && uv build -q --wheel -o $here/dist/intelgraph-wheel) && ls $here/dist/intelgraph-wheel
echo "built $out: $(find $out -type f | wc -l | tr -d ' ') files, $(du -sh $out | cut -f1)"

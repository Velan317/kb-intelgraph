set -e
cd $HOME/Projects/kb-intelgraph/eval; cat > build_heldout.py <<'EOF'
import json,os
KB='lab/hw-kb-rag-lab/knowledge_base/'
meta={p['id']:p for p in json.load(open(KB+'manifest.json'))['pages']}
txt={f[:-3]:open(KB+'pages/'+f).read().lower() for f in os.listdir(KB+'pages')}
A=[ # page, style, fact, question
("58986104","component","kubeadm:cluster-admins","After the kubeadm change that splits out super-admin.conf, which RBAC group does the regular admin.conf credential get bound to?"),
("38043944","paraphrase","5,000 worker nodes","What cluster size did the EKS folks say they wanted to publish upstream e2e test results for?"),
("26788304","loose-name","alertmanager-gitlab-monitoring-promethe-alertmanager","Alertmanager isn't delivering notifications. Per the runbook, which GKE workload in gitlab-ops do I open to read its container logs?"),
("14432024","loose-name","minutes to 6 hours","In the zonal/regional recovery guide, how old can the Postgres disk snapshots be when we restore from them?"),
("59082971","paraphrase","count maximum 1001 records","For list pages on huge tables, what's the recommended cap when counting rows for the total badge instead of doing an exact COUNT?"),
("93674775","loose-name","Mimir prometheus-agent ScrapeConfig","Why is the pgbouncer job filtered out of the query behind the Patroni scrape failures alert?"),
("32080507","long-request","might take 20m or so to finish","We're re-seeding a Geo secondary's Postgres in staging and need to size the maintenance window for the change request: roughly how long does the wal-g backup-fetch step take?"),
("92502411","component","only_ddl","What block_level applies by default in config/database_change_lock.yml when the lock doesn't specify one?"),
("70391311","paraphrase","waits up to 25 seconds","When I run an explain through the Postgres.ai command-line tool instead of the chat UI, how long does it wait for the command to finish by default?"),
("98479689","paraphrase","configured up to 10 minutes","What's the longest execution timeout we can set on an Azure Function before we'd have to look at the premium plan?"),
("36211035","long-request","makeFieldSchemaFromZod","New sub-module for the scaffolder: we want a custom form field whose JSON schema and TypeScript types are generated from a zod schema. Which helper should the LLD use for that in the custom field extension approach?"),
("72108853","loose-name","Authentication Method","Setting up the OneLogin OIDC app for Backstage sign-in: what do we have to change on the app's SSO tab?"),
("54602625","paraphrase","SingleLinePipeline","Which markdown rendering pipeline handles issue and MR titles, and does it run the full markdown parser?"),
("17116791","paraphrase","minimum valid value for expirationSeconds is 600","What's the shortest certificate lifetime a client may request when it submits a certificate signing request to the Kubernetes API?"),
("64745073","long-request","chef-client.prom","Fix request: the failing chef-runs alert keeps firing after we've already repaired the node. Create the fix design; which file does node exporter read the chef-client metrics from so we can reset the error value?"),
("18364272","component","shared/external-diffs/merge_request_diffs","Under which path does ExternalDiffUploader store externally stored merge request diffs?"),
("53332157","paraphrase","--skip-if-unchanged","How do I stop our docs CI job from re-uploading the generated documentation site to the bucket when nothing in it changed?"),
("23496825","long-request","Gitlab::GithubImport::ReplayEventsWorker","New module for importing pull request review requests from GitHub through the timeline events endpoint: which worker consumes the queued events from Redis in order?"),
("14756500","paraphrase","kubernetes.io/metadata.name","Which label does the API server automatically stamp on every namespace so network policies can select a namespace by its name?"),
("75576337","loose-name","areas where lazy-loading is not needed","Per our ADR on naming element and component options, when is it OK to use the plain synchronous element option?"),
("36319451","loose-name","up to 30 minutes for the control-plane upgrade","In the GKE upgrade runbook, how long should I wait on the control plane step before verifying it?"),
("14128945","component","10-minute cron schedule","How often does MarkRepositoryAsReadyEventWorker run to check whether a repository's embeddings are finished?"),
("71921048","loose-name","Token A rotates 90 days before expiry","The HTTP Router on-call guide mentions a dual-token rotation. How far ahead of expiry does the first token rotate?"),
("42213827","loose-name","VERSION = '0.2.4'","From the import/export development docs, what is the current export version constant?"),
("18707754","paraphrase","Defaults to 100 MB","If I call the memory-leak chaos endpoint on a test instance without a size parameter, how much memory does it leak?"),
("77485795","long-request","isResourcePermission","We need a policy that blocks every action on catalog entities unless the caller owns the entity, without listing each permission one by one: which helper matches all permissions of a given resource type when writing the permission policy?"),
("75166481","loose-name","greater than 9 minutes","From the long-running transaction alert runbook for Patroni: what transaction age does the alert expression test for?"),
("19991970","paraphrase","RSpec or Rake tasks","What should we use to automatically regression-test our LLM prompts as a quality control step?"),
("30828197","long-request","failed allocation after 5 attempts","Fix design needed for the logging pipeline: Elasticsearch shards stay unassigned and logs stop appearing in Kibana. At what point does the troubleshooting flow say to retrigger shard allocation?"),
("90257403","paraphrase","Data Volume Containers","Named Docker volumes replaced which older pattern for sharing data between containers?"),
("52982942","component","Patroni's REST API on port 8009","Where is the patroni_is_paused value read from, and on which port?"),
("79135182","loose-name","which actually means one year","Following the Danger bot docs to enable it in another project: what expiry does the project access token effectively end up with?"),
("77381485","loose-name","default host 0.0.0.0:8080","In the Elastic Stack logging chapter, what address does the Logstash http input listen on by default when Serilog ships logs to it?"),
("35025762","component","FormDecoratorBlueprint","I built a decorator with createScaffolderFormDecorator. What do I register it with as an extension in the new frontend system?"),
("84578688","long-request","latest 3 minor GitLab releases","We're planning the Go toolchain bump for our component and need the backport policy in the epic: across how many GitLab releases must we keep supporting the Go versions that Distribution ships?"),
("84617179","paraphrase","more than 30 times in a single Rails request","How many Gitaly calls within one web request trip the n+1 detection error?"),
("82332173","paraphrase","backup_information.yml","Which metadata file at the top level of a backup archive records the parameters and status of the backup run?"),
("93068468","paraphrase","enableServiceLinks","Pods fail to start because the injected service environment variable list gets too long. Which pod spec field turns that injection off?"),
("88894537","loose-name","BOT_DISABLED","From the inc-automate runbook: which environment variable is the kill switch that halts every action the bot takes?"),
("65338576","long-request","use camelCase for action IDs","New module: custom scaffolder actions for our software templates. Create the LLD; what naming convention must the action IDs follow so step output expressions resolve?"),
]
T=[
("paraphrase","What shared_buffers value do we run on the Patroni main cluster in production?",["shared_buffers"]),
("long-request","PgBouncer saturation fix: create the fix design. What max_client_conn is currently configured on the gprd PgBouncer pools?",["max_client_conn"]),
("paraphrase","What CPU utilization target does the horizontal pod autoscaler use for the Backstage backend deployment?",["targetCPU","averageUtilization"]),
("paraphrase","What retention period is configured on the Kafka topic that carries our audit events?",["retention.ms","log.retention"]),
("loose-name","Which TLS cipher suites does the HTTP Router enforce at the Cloudflare edge?",["cipher suite"]),
("loose-name","Per the zonal and regional recovery guide, what is the RTO in minutes for a full regional recovery into us-central1?",["rto of","rto is"]),
("component","How many RU/s are provisioned for the ordering microservice's Cosmos DB container?",["ru/s","request units"]),
("component","What GOMEMLIMIT value is set for the Gitaly processes on the production file servers?",["gomemlimit"]),
]
items=[]
for i,(pid,style,fact,q) in enumerate(A,1):
  assert fact.lower() in txt[pid],(pid,fact)
  assert fact.lower() not in q.lower(),pid
  assert 2<=len(fact.split())<=8 or any(c in fact for c in ':/._-'),fact
  other=sum(1 for k,v in txt.items() if k!=pid and fact.lower() in v)
  items.append({"id":f"H{i:02d}","kind":"answer","style":style,"question":q,"page":pid,"title":meta[pid]['title'],"facts":[fact],"fact_other_pages":other})
for j,(style,q,terms) in enumerate(T,len(A)+1):
  hits={t:sum(t.lower() in v for v in txt.values()) for t in terms}
  assert not any(hits.values()),(q,hits)
  items.append({"id":f"H{j:02d}","kind":"trap","style":style,"question":q,"page":None,"title":None,"facts":[],"fact_other_pages":0,"absent_terms":terms})
about=("Held-out set written without reading retrieval code. 40 answer pages drawn with random.seed(7) shuffle over sorted pages/*.md, skipping pages <1500 chars "
"and one link-list index page (79606475 'The Backend System'). One fact per page, copied verbatim (2-8 words or a single distinctive identifier), checked "
"case-insensitively against the page; fact_other_pages = number of other pages containing it. Questions avoid the fact string and mostly the title. "
"8 traps ask for specific values whose key terms were grepped and found in zero pages; expected behaviour is refusal.")
json.dump({"about":about,"items":items},open('heldout.json','w'),indent=1)
# validate
d=json.load(open('heldout.json'));it=d['items']
assert len(it)==48 and sum(x['kind']=='answer' for x in it)==40
for x in it:
  if x['kind']=='answer': assert all(f.lower() in txt[x['page']] for f in x['facts'])
from collections import Counter
print(Counter((x['kind'],x['style']) for x in it))
print('other-page dist',Counter(x['fact_other_pages'] for x in it if x['kind']=='answer'))
for x in it:
  if x['kind']=='answer' and x['fact_other_pages']>3: print(x['id'],x['facts'],x['fact_other_pages'])
EOF
python3 build_heldout.py
cd $HOME/Projects/kb-intelgraph/eval; sed -i '' "s/  assert 2<=len(fact.split())<=8 or any(c in fact for c in ':\/._-'),fact/  assert len(fact.split())<=8,fact/" build_heldout.py; python3 build_heldout.py
cd $HOME/Projects/kb-intelgraph/eval; sed -i '' 's/"more than 30 times in a single Rails request"/"called more than 30 times"/' build_heldout.py; python3 build_heldout.py
cd $HOME/Projects/kb-intelgraph/eval; python3 - <<'EOF'
p='build_heldout.py';s=open(p).read()
s=s.replace('"Authentication Method","Setting up the OneLogin OIDC app for Backstage sign-in: what do we have to change on the app\'s SSO tab?"',
 '"/api/auth/onelogin/handler/frame","Setting up the OneLogin OIDC app for Backstage sign-in: what redirect URI do we register on the app\'s configuration tab for local dev?"')
open(p,'w').write(s)
EOF
python3 build_heldout.py && python3 -c "import json;print(len(json.load(open('heldout.json'))['items']))"

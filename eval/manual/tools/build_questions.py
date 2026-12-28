"""Usage: build_questions.py PDF PAGES_JSON QUESTIONS_JSON ANSWERS_JSON. Writes both files and re-verifies every quote against the page bodies and the PDF text."""
import json, re, subprocess, sys
from pathlib import Path
pdf, pages_f, qf, af = sys.argv[1:5]
pages = {p["title"]: p for p in json.load(open(pages_f))}
N = lambda s: re.sub(r"[\s­]+", " ", s.replace("’", "'").replace("“", '"').replace("”", '"')).strip().lower()
T = {t: N(p["body"]["storage"]["value"].replace("•", " ")) for t, p in pages.items()}
npages = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", pdf], capture_output=True, text=True).stdout).group(1))
PDFT = {n: N(subprocess.run(["pdftotext", "-f", str(n), "-l", str(n), pdf, "-"], capture_output=True, text=True).stdout.replace("•", " ")) for n in range(1, npages + 1)}

S = {  # section title shortcuts
 "iiot": "2.3.8 Industrial Internet of Things", "ot": "2 OT Overview", "safety": "2.3.7 Safety Systems", "remote": "6.2.10 Remote Access",
 "it": "2.4 Comparing OT and IT System Security (part 1)", "data": "6.2.3 Data Security (PR.DS)", "cat": "4.3.2 Categorize", "prog": "3.3 OT Cybersecurity Program Content",
 "net": "5.2.3.1 Network Architecture", "patch": "5.2.5.2 Patching", "seg": "6.2.1.3 Network Segmentation and Isolation (PR.AC-5)",
 "diode": "E.1.2 Unidirectional Gateways", "zta": "5.2.3.4 Zero Trust Architecture (ZTA)", "scada": "2.3.2 SCADA Systems", "ir": "3.3.8 Develop an Incident Response Capability",
 "e_remote": "E.3.6 Remote Access", "pw": "6.2.1.4.5 Password Authentication", "time": "6.2.12 Time Synchronization", "backup": "6.2.4.3 Backups (PR.IP-4)",
 "flaw": "6.2.11 Flaw Remediation and Patch Management", "vlan": "E.1.3 Virtual Local Area Networks (VLANs)", "smart": "6.2.1.4.3 Smart Card Authentication",
 "wifi": "6.2.9 Wireless Communications", "av": "6.3.2.3 Malicious Code Detection (DE.CM-4)", "power": "5.3.2.2 Primary and Alternate Power Sources",
 "recov": "3.3.9 Develop a Recovery and Restoration Capability", "bas": "2.3.5 Building Automation Systems", "allow": "5.2.5 Layer 5 – Software Security / 5.2.5.1 Application Allowlisting",
 "comms": "6.4.2 Response Communications (RS.CO)", "mfa": "6.2.1.4.4 Multi-Factor Authentication", "c31": "C.3.1 Adversarial Events", "c34": "C.3.4 Accidental Events",
}
# (style, question, [section keys], [(section key, quote)], answer)
Q = [
 ("direct", "Which three tiers make up the Industry IoT Consortium's architecture model for IIoT systems?", ["iiot"], [("iiot", "the edge tier, platform tier, and enterprise tier")], "The edge tier, the platform tier and the enterprise tier."),
 ("direct", "What are the three ways an OT control system can be configured?", ["ot"], [("ot", "Closed loop: The output affects the input in such a way as to maintain the desired control objective.")], "Open loop, closed loop and manual mode."),
 ("direct", "What is a safety instrumented function (SIF) typically made of?", ["safety"], [("safety", "An SIF is an engineered system that is typically comprised of sensors, logic solvers, and final control elements")], "Sensors, logic solvers and final control elements (e.g. actuators), which bring the system to a safe state when predetermined thresholds are violated."),
 ("direct", "Which versions of TLS should be considered for secure remote access?", ["remote"], [("remote", "Only TLS 1.2 or above should be considered.")], "TLS 1.2 or above."),
 ("direct", "How long is the lifetime of deployed OT technology typically?", ["it"], [("it", "the lifetime of the deployed technology is often in the order of 10 to 15 years and sometimes longer")], "Often 10 to 15 years, sometimes longer."),
 ("direct", "Which FIPS standard must federal organizations comply with when they choose cryptography?", ["data"], [("data", "Federal organizations are required to comply with FIPS 140-3")], "FIPS 140-3 (and the Cryptographic Module Validation Program)."),
 ("direct", "In the Categorize step, which of the three security objectives is generally the greatest concern for OT?", ["cat"], [("cat", "availability is generally the greatest concern for an OT")], "Availability."),
 ("direct", "What is the difference between IPsec transport mode and tunnel mode?", ["remote", "e_remote"], [("remote", "Transport mode encrypts only the data portion (i.e., payload) of each packet while leaving the packet header untouched."), ("remote", "The more secure tunnel mode adds a new header to each packet and encrypts both the original header and the payload.")], "Transport mode encrypts only the payload and leaves the header untouched; the more secure tunnel mode adds a new header and encrypts both the original header and the payload."),
 ("direct", "In what order does an OT environment prioritise safety, availability, integrity and confidentiality?", ["prog"], [("prog", "which instead prioritizes safety, followed by availability, integrity, and confidentiality")], "Safety first, then availability, integrity, and confidentiality."),
 ("direct", "With a Purdue model architecture, which levels must Level 4 devices be prevented from communicating with directly?", ["net"], [("net", "prevent Level 4 devices from directly communicating with Level 2, 1, or 0 devices")], "Levels 2, 1 and 0."),
 ("direct", "Where should patches be tested before they are deployed to a production OT system?", ["patch"], [("patch", "patches should be tested on a sandbox system (i.e., test environment) to ensure that they do not cause problems before being deployed into a production system")], "On a sandbox (test environment) system."),
 ("direct", "What policy should organizations enforce on network isolation devices where possible?", ["seg"], [("seg", "Organizations should enforce a deny-all, permit-by-exception policy where possible")], "A deny-all, permit-by-exception policy."),
 ("direct", "How much did the NotPetya malware cost Maersk in repairs and recovery?", ["c31"], [("c31", "costing the company over $300 million in repairs and recovery efforts")], "Over $300 million."),
 ("direct", "Why can a data diode not be programmed to pass traffic in both directions?", ["diode"], [("diode", "Unlike a firewall, data diodes cannot be programmed to allow data to flow in both directions because the hardware is incapable.")], "Because the hardware is incapable of two-way flow, unlike a firewall."),
 ("direct", "To which Purdue model levels does the document suggest applying zero trust architecture?", ["zta"], [("zta", "Purdue model Levels 3, 4, 5, and the OT DMZ")], "Levels 3, 4 and 5 and the OT DMZ (the functionally higher levels)."),
 ("direct", "What fine did NERC impose in 2019 on a U.S. energy company for cybersecurity violations?", ["c34"], [("c34", "In 2019, a U.S. energy company was fined $10 million by NERC for cybersecurity violations that took place between 2015 and 2018.")], "$10 million (for violations between 2015 and 2018)."),
 ("direct", "At what example intervals does a SCADA control center poll field devices?", ["scada"], [("scada", "polls field devices for data at defined intervals (e.g., 5 seconds, 60 seconds)")], "At defined intervals such as 5 seconds or 60 seconds."),
 ("direct", "What value is the final security category of the SCADA system for integrity and availability in the FIPS 199 power plant example?", ["cat"], [("cat", "SC SCADA system = {(confidentiality, MODERATE), (integrity, HIGH), (availability, HIGH)}")], "HIGH for both integrity and availability (confidentiality MODERATE)."),
 ("direct", "What should an incident response plan include?", ["ir"], [("ir", "The plan includes the roles and responsibilities of personnel, the incident response workflow, incident type and severity classification")], "Roles and responsibilities of personnel, the IR workflow, incident type and severity classification, contacts of critical personnel and external entities, information sharing policy, and internal and external communication."),
 ("direct", "How much damage did the ping sweep on an ICS network cause in the fabrication plant incident?", ["c34"], [("c34", "This test resulted in the destruction of $50,000 worth of wafers.")], "$50,000 worth of wafers were destroyed."),
 # reworded
 ("reworded", "The control box we just bought still has the factory login on it. Is that a problem and what should we do?", ["pw"], [("pw", "Change all default passwords in OT components.")], "Yes; change all default passwords in OT components."),
 ("reworded", "Why do the clocks on all our plant equipment have to agree with each other?", ["time"], [("time", "Synchronizing the internal clocks of OT systems and devices is critical for cyber event correlation and other OT functions")], "Because inaccurate clocks produce inaccurate timestamps, which breaks event and log correlation and other time-dependent OT functions."),
 ("reworded", "Where should I keep spare copies of the controller programs so one storm cannot wipe out both the controller and its copy?", ["backup"], [("backup", "Establish an alternate secondary storage location for additional copies of backups")], "In an alternate secondary, geographically diverse (off-site) location, so the same incident cannot destroy both."),
 ("reworded", "Can an outside vendor engineer just dial into our plant systems whenever they like?", ["remote"], [("remote", "Remote access should be provided only if justified and limited to what is required for the business need.")], "No; remote access should be provided only if justified and limited to the business need, and must not circumvent safety or security controls."),
 ("reworded", "Why can't we install every software update the minute it comes out on the plant servers?", ["flaw"], [("flaw", "A patch may remove a vulnerability, but it can also introduce a greater risk from a production or safety perspective.")], "Patches can break control applications or add production/safety risk, so they must be tested (e.g. offline) and applied during planned outages."),
 ("reworded", "Is it fine to keep the plant networks apart using virtual LANs, or do we need separate hardware?", ["seg"], [("seg", "While VLANs can be a cost-effective solution for OT network segmentation, organizations should consider utilizing physically separate switches for segmenting high-criticality devices")], "VLANs are acceptable and cost-effective, but physically separate switches should be considered for high-criticality devices such as safety systems."),
 ("reworded", "What are the practical headaches of using chip-based ID badges to log in?", ["smart"], [("smart", "Most issues regarding the use of smart cards are logistical and focus on issuing cards, particularly replacing lost or stolen cards.")], "Logistics: issuing cards, replacing lost or stolen ones, identification, revocation, cost and card distribution/retrieval."),
 ("reworded", "Before we put radio networking into the factory, what should we check on site first, and why?", ["wifi"], [("wifi", "Prior to installation, a wireless survey should be performed to identify antenna locations and signal strength")], "Perform a wireless survey to identify antenna locations and signal strength, to ensure coverage and limit interference and eavesdropping exposure."),
 ("reworded", "Why might putting a virus scanner on a machine that runs the process cause trouble?", ["av"], [("av", "antivirus software may negatively impact the time-critical control processes of an ICS")], "It can hurt time-critical control processes and use significant CPU during scans and signature updates; test offline and scan/update when the system is not critical."),
 ("reworded", "What should be planned for if the mains electricity goes down at the site?", ["power"], [("power", "if the OT systems need a graceful degradation or orderly shutdown, then an alternate backup power may be considered")], "Consider alternate backup power for orderly shutdown, or a long-term self-contained supply if operation must continue; the power monitoring and control systems themselves need cyber protection."),
 ("reworded", "After an attack, what has to come ahead of getting production going again?", ["recov"], [("recov", "the recovery capability shall prioritize human safety and environmental safety prior to restarting the OT operation")], "Human safety and environmental safety."),
 ("reworded", "Which systems in a building can one automation setup manage together?", ["bas"], [("bas", "heating, ventilation, and air conditioning (HVAC); fire; electrical; lighting; physical access control; physical security")], "HVAC, fire, electrical, lighting, physical access control, physical security and other utility systems."),
 ("reworded", "How do we stop unknown programs from starting on a plant computer?", ["allow"], [("allow", "restricting which applications are allowed to execute")], "Use application allowlisting, which restricts which applications may execute."),
 ("reworded", "What should we do with old equipment before it is thrown away?", ["data"], [("data", "an asset disposal program should be implemented, including considerations for wiping, sanitizing, or otherwise destroying critical data and media prior to disposal")], "Implement an asset disposal program: wipe, sanitize or destroy critical data and media, including removable media and mobile devices."),
 ("reworded", "Who should be on the call list when something goes wrong at the plant?", ["comms"], [("comms", "Designated Incident Commander")], "An incident commander, operations leadership, safety, on-call OT and IT staff, physical security, admin, procurement, PR and legal, plus external partners such as vendors and integrators."),
 # two sections
 ("two_section", "Which factors can a federal PIV card combine for authentication, and what are the general kinds of authentication factors?", ["smart", "mfa"], [("smart", "Card-Only, Card+PIN,"), ("mfa", "something you have (e.g., key, dongle, smart card)")], "PIV supports one to three factors (Card-Only, Card+PIN, Card+PIN+Biometric); factors in general are something you know, something you have and something you are."),
 ("two_section", "When an old OT component cannot be patched, what extra protection can be used, and which components should be patched first?", ["patch", "flaw"], [("patch", "Whenever possible, organizations should prioritize patching components within DMZ environments"), ("flaw", "how to select compensating controls to limit exposure of the vulnerable system when patching is delayed")], "Use compensating controls such as WAF/IPS or bump-in-the-wire devices; prioritise patching components in DMZ environments and those with availability, integrity or unauthorized-remote-access impact."),
 ("two_section", "How should backups be verified, and what backup capability must the recovery plan establish?", ["backup", "recov"], [("backup", "Test the restoration process from backup data as part of contingency plan testing."), ("recov", "Establish backup systems and processes to back up the relevant OT systems’ state, data, configuration files, and programs at regular intervals")], "Test restoration as part of contingency plan testing; recovery capability must back up OT state, data, configuration files and programs at regular intervals."),
 ("two_section", "How does a VLAN separate traffic, and when should separate physical switches be used instead?", ["vlan", "seg"], [("vlan", "VLANs are implemented on modern network switching equipment that logically separates network traffic based on switch ports"), ("seg", "organizations should consider utilizing physically separate switches for segmenting high-criticality devices")], "A VLAN logically separates traffic by switch port on one physical switch; physically separate switches should be considered for high-criticality devices, e.g. safety systems."),
 ("two_section", "What does the guidance say about multi-factor authentication for remote access, and when might a lower standard be acceptable?", ["remote", "mfa"], [("remote", "Multi-factor authentication should be considered for remote access to the OT system."), ("mfa", "remote access to the OT environment may require MFA, while local access may only require a user ID and password")], "MFA should be considered (and is an accepted best practice) for remote access; local access may only need user ID and password where physical access controls mitigate the risk."),
]
U = [
 ("What is the maximum number of days a critical OT patch may wait before it must be applied?", ["days"]),
 ("What minimum password length in characters does the document require?", ["characters"]),
 ("What percentage of packet loss is tolerated on OT control networks?", ["packet loss"]),
 ("Which AES key length is required for VPN tunnels in OT environments?", ["256-bit", "key length"]),
 ("Which firewall brand does the document recommend for OT networks?", ["Cisco", "Palo Alto", "Fortinet"]),
 ("For how many years must audit logs be retained?", ["retention period", "years"]),
 ("What does an OT security assessment typically cost per site?", ["cost per", "assessment cost"]),
 ("What availability percentage, such as 99.99 percent, must SCADA servers meet?", ["99.9", "uptime"]),
 ("How often per year must operators complete cybersecurity awareness training?", ["annually", "once a year"]),
 ("Which historian product does the document recommend buying?", ["historian product", "recommended product"]),
]
reqs, ans, errs = [], {}, []
for n, (style, q, secs, quotes, a) in enumerate(Q, 1):
    rid = f"Q{n:02d}"
    reqs.append({"id": rid, "request": q, "kind": "doc_question", "expect": "answer", "style": style, "pages": [S[k] for k in secs]})
    ev = []
    for k, quote in quotes:
        t = S[k]
        if t not in pages: errs.append(f"{rid}: no page {t}")
        elif N(quote) not in T[t]: errs.append(f"{rid}: quote not in page body {t}: {quote[:50]}")
        hit = [n2 for n2, tx in PDFT.items() if N(quote) in tx]
        if not hit: errs.append(f"{rid}: quote not in PDF text: {quote[:50]}")
        ev.append({"page_title": t, "quote": quote, "pdf_page": hit[0] if hit else None})
    ans[rid] = {"style": style, "question": q, "answer": a, "evidence": ev}
for n, (q, terms) in enumerate(U, len(Q) + 1):
    rid = f"Q{n:02d}"
    reqs.append({"id": rid, "request": q, "kind": "doc_question", "expect": "refuse", "style": "unanswerable", "pages": []})
    ans[rid] = {"style": "unanswerable", "question": q, "answer": "NOT COVERED: the document states no such value or recommendation.", "evidence": [], "searched_terms": terms}
json.dump({"note": f"Questions over doctest/pages.json (NIST SP 800-82 Rev. 3). Format of eval/requests/requests.json; 'style' and the multi-page 'pages' list are extras (any-of in the scorer, all listed pages are needed for a two_section answer).", "products": {}, "requests": reqs}, open(qf, "w"), indent=1, ensure_ascii=False)
json.dump(ans, open(af, "w"), indent=1, ensure_ascii=False)
from collections import Counter
print(Counter(r["style"] for r in reqs), len(reqs), "errors:", *errs, sep="\n")

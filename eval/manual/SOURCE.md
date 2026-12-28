# Source document

- Title: Guide to Operational Technology (OT) Security (NIST Special Publication 800-82 Revision 3)
- Publisher: National Institute of Standards and Technology (NIST), U.S. Department of Commerce, September 2023
- URL: https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-82r3.pdf (DOI 10.6028/NIST.SP.800-82r3)
- Licence: work of the U.S. federal government, not subject to copyright in the United States (17 U.S.C. 105), per the publication's own notice
- SHA-256 of the copy the questions were written against: 608f554514d381853e24e0b33123b7080fbd757826f460032690aade63394616
- Pages: 316 PDF pages (front matter 1-17, body 18-155, references/acronyms/glossary 156-185, appendices C-F 186-315, change log 316)
- Downloaded 2026-12-23 with a generic User-Agent, into its own folder only; read with `python -I` and pdftotext, never executed.
- Excluded from pages.json: front matter, References, Appendix A (acronyms), Appendix B (glossary), Appendix G (change log).
- Rebuild the pages: `eval/manual/fetch.sh` (runs `python -I tools/build_pages.py <pdf> pages.json`).
- Rebuild and re-verify the questions (not needed to score): `python -I tools/build_questions.py <pdf> pages.json questions.json answers.json`.

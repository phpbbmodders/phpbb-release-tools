# Extended validation of an extension

"Extended validation" means two things done together on the same package:

1. The phpBB Extensions Team's validation, which reads the code and doesn't run it.
2. The phpbbmodders visual process, which runs the extension, opens every page and looks at it.

Neither replaces the other. The first finds missing permission checks, hard-coded text and policy problems. The second finds pages that crash, overlap or make no sense.

It is a review, so it changes nothing in the extension. Fixes come afterwards as their own change, and then the validation is run again.

## Steps

1. **Package.** Build the ZIP with `git-extensions.sh --create`, extract it, and use the extracted folder for everything below. Note the commit it was built from.
2. **Read.** Run the `phpbb-extension-validation` skill with its references, on every file and every style, through to its report.
3. **Scan.** Do section 1 of the [release checklist](release-checklist.md): EPV, PHP syntax, code sniffer, tests and `template_a11y.py`.
4. **Run.** Do section 2: `db-matrix.sh --keep` on all five databases, for each phpBB branch the extension supports.
5. **Look.** Do section 3: `page_tour.py --odd-input` on one board per branch, with data filled in first. Open every picture in `index.html`, desktop and phone. This step isn't done until someone has looked at them all; a clean result from the script is not enough.
6. **Break.** Do sections 4 and 5: odd input, each setting, each kind of user, update, read-only folder, going back, and removal.
7. **Confirm.** Reproduce each fault found by reading on a test board where that is cheap. Drop the ones that don't happen.

## Report

- The skill's report, in its own format, with its recommendation.
- A separate list of what running and looking found, with the page, phpBB branch and picture for each.
- What was run, with the results, and what was not run and why. A step that was skipped is never reported as passed.

The skill belongs to the phpBB Extensions Team and isn't changed for this. Findings from steps 3 to 6 stay out of its report unless they also break a rule in phpBB's validation policy.

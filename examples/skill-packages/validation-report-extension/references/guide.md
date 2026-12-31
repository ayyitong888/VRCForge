# Evidence and severity

A compiler message can prevent later validation from running. When this happens the downstream status is unknown, even if no SDK errors were returned.
[NDMF](https://ndmf.nadena.dev/) operates on a build copy. An error in a generated object may originate from an authoring component. Where available, retain the link to that component alongside the generated path.

A release blocker requires evidence that the relevant target cannot proceed. A performance warning may describe a limitation in visibility or quality instead. The actual SDK result takes priority over guesses based on label wording.
A platform comparison needs a result or documented requirement for each target. A single successful desktop report leaves mobile checks open.

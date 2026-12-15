Admonymous is a web app that allows users to solicit anonymous feedback. Each user receives a unique URL (for example https://admonymous.co/eloise). Anyone who visits the URL can anonymously submit a message, at which point a notification is sent to the recipient.

Python dependencies

Edit requirements.in for direct dependencies. App Engine installs requirements.txt,
which locks the full dependency tree with hashes. Regenerate it with Python 3.12
in a virtual environment and commit both files together.

    python -m pip install pip-tools
    pip-compile --generate-hashes --no-emit-index-url --strip-extras requirements.in

To refresh an indirect dependency, add --upgrade-package NAME to pip-compile.
Install and test in a clean Python 3.12 environment.

    python -m pip install --require-hashes -r requirements.txt
    python -m unittest discover -s tests

Dependabot checks for updates weekly. GitHub Actions runs pip-audit on Mondays
and on pull requests that change the dependency files or the audit workflow.

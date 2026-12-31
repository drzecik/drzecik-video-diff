# Security and privacy

Work on a local copy you control. Run the CLI from a trusted checkout. Review its output before sharing it with people or providing it to a hosted model. An agent may transmit the prompt and the tool output to its provider even when the CLI runs entirely offline.

Keep the checkout, inputs, temporary directory and executable search path on trusted local storage. Avoid network mounts and synced directories. Path checks cannot identify all remote or cloud-backed filesystems. Keep other programs from changing these files during a check or installation. Review the files you plan to commit, including generated reports, before pushing a repository.

Do not upload raw reports, credentials, real configuration files, private recordings or chat histories to a public issue. If you find a security issue, email [kontakt@sedno.info](mailto:kontakt@sedno.info) with the version, platform, impact and a synthetic reproducer. Leave out personal data and working secrets.

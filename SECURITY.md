# Security policy

This project executes explicitly declared local compiler and trace-command argv. Do not
run unreviewed receipt manifests in privileged CI environments. Both commands inherit the
complete environment, so every secret available to this tool is available to them.

Report a vulnerability privately through the contact route listed at
https://khomdev.org. Do not include private keys, seed phrases, production credentials,
or transaction-signing material in reports.

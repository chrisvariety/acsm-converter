# Vendored dependencies

The build expects a copy of [libgourou](https://forge.soutade.fr/soutade/libgourou)
at `vendor/libgourou`, with [uPDFParser](https://forge.soutade.fr/soutade/uPDFParser)
at `vendor/libgourou/lib/updfparser`. It is not tracked in this repository (see
`.gitignore`) and must be present on the machine that builds the image:
`fly deploy` uploads it as part of the build context, and the Dockerfile builds
it from there, so no network access to the upstream forge is needed.

We use a lightly patched fork, based on libgourou 324c566 (v0.8.9) and
uPDFParser 6060d12. The patches add a few `acsmdownloader` options that
`scripts/server.py` relies on, plus some bug fixes; they are described in the
fork's own `FORK.md`.

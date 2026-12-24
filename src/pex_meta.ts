// src/pex_meta.ts — which runtime (fabric.pex) this package carries (ADR 0016).
//
// In git this is a placeholder (no hash: a source checkout carries no
// built runtime). A release overwrites it with scripts/stage-pex.ts, next to
// assets/fabric.pex, built once in CI from the tagged commit. The CLI
// refuses PEX bytes that do not match `sha256`.

/** The runtime a package version carries. */
export interface PexMeta {
  /** The package version the PEX was built for. */
  readonly version: string;
  /** Hex sha256 of assets/fabric.pex; "" in a source checkout. */
  readonly sha256: string;
  /** Its size in bytes; 0 in a source checkout. */
  readonly bytes: number;
  /** The lowest `python3` a target may have, e.g. "3.11". */
  readonly minPython: string;
  /** The commit the package was built from (absent in a source checkout). */
  readonly commit?: string;
  /** Whether that build had tracked local changes. */
  readonly dirty?: boolean;
}

export const PEX_META: PexMeta = {
  version: "0.0.0",
  sha256: "",
  bytes: 0,
  minPython: "3.11",
};

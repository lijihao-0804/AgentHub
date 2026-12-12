/** The approval projection supplies an identity, so keep its namespace when formatting the label. */
export function toolLabel(identity: string): string {
  return identity.replaceAll("_", " ").replaceAll(".", " / ");
}

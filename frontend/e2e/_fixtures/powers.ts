/**
 * What the server sends as ``my_permissions`` for each kind of access to a
 * record. Kept to the entries a screen reads; the levels themselves are
 * asserted in backend/tests/test_access_levels_on_record.py.
 */
const READER = ["read:metadata", "read:report"];
const COLLABORATOR = [...READER, "write:annotations", "write:report"];
const MANAGER = [...COLLABORATOR, "share", "share:delegate", "delete"];
const HOLDER = [...MANAGER, "erase:record", "transfer:ownership"];

export const POWERS = {
  viewer: READER,
  editor: COLLABORATOR,
  manager: MANAGER,
  holder: HOLDER,
} as const;

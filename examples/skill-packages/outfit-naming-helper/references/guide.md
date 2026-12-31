# Reference rename semantics

## Game objects
A `game_object` operation targets a specific transform. Clip paths are relative to their animation root, so a renamed ancestor can affect every descendant binding. Components bound to object references may retain identity even when their displayed name changes.

## Parameters
A `parameter` operation refers to a name in a specified control graph. Consumers can include transitions, blend trees, menu controls and parameter drivers. [MA Parameters](https://modular-avatar.nadena.dev/docs/reference/parameters) can change names when an avatar is built.
A control's label is independent of the parameter it writes. A matching substring in another branch or shared clip is insufficient evidence of ownership.
An unsupported consumer makes the extent of a migration uncertain. A complete result states what was actually updated and what remains unresolved.

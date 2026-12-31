# Reading scan results

A Renderer references slots. Slots can reuse materials, and materials can share a shader. Counting a shared material once per slot overstates the number of distinct assets.

[VRChat expression controls](https://creators.vrchat.com/avatars/expression-menu-and-controls/) use named parameters. Local-only parameters and synchronized parameters have different costs. Build-time parameter generation can change the final list.

An unresolved reference in the inspected instance is a concrete finding. A control missing from the source menu may instead be generated during the build. Evidence from the generated avatar can resolve this difference.

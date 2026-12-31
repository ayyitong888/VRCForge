# Performance evidence

## Scope
[VRChat performance rankings](https://creators.vrchat.com/avatars/avatar-performance-ranking-system/) are platform-specific. A result for a desktop build cannot stand in for a mobile build, even when both originate from the same Prefab.
[NDMF](https://ndmf.nadena.dev/) can transform an avatar at build time. A difference between source and build counts may describe a valid transformation.

## Trade-offs
A lower texture resolution affects surface detail. Removing a seemingly unused bone can affect skinning or a PhysBone chain. Merging skinned renderers may change bounds or animated references.
When the plan supplies a recommendation without a measured saving, the evidence supports prioritization only. Report the dependency or missing measurement that limits the comparison.

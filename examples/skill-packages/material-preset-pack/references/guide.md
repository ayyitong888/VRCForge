# Material reference

`balanced-toon` is a general toon baseline. `quest-conservative` reduces the suggested smoothness and specular strength. The authoritative values live in the bundled preset data.

The inventory links a renderer and slot to an actual material. A material edit affects every referencing slot, while a slot override can isolate a variant. Animated slot replacements can put the source material back.

[lilToon main color](https://lilxyzw.github.io/lilToon/ja_JP/color/maincolor.html) includes texture modulation and additional layers. Its [rendering mode](https://lilxyzw.github.io/lilToon/ja_JP/base/base.html) determines whether a particular alpha change can be visible. Shader keywords and texture masks can make two equal values look different.

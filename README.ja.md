<div align="center">

![VRCForge — AI Agent + MCP for VRChat Avatar Editing](docs/assets/vrcforge-atelier-banner.png)

[![Stable](https://img.shields.io/github/v/release/ayyitong888/VRCForge?label=stable&style=flat-square)](https://github.com/ayyitong888/VRCForge/releases/latest)
[![License GPL-3.0-only](https://img.shields.io/badge/license-GPL--3.0--only-64748b?style=flat-square)](LICENSE)
![Windows x64](https://img.shields.io/badge/platform-Windows%20x64-0ea5e9?style=flat-square)

[简体中文](README.md) · [English](README.en.md) · **日本語**

**[公式サイト](https://ayyitong888.github.io/VRCForge/ja/)**

</div>

# VRCForge · Unity でアバター改変を手伝う AI エージェント

AI に「この衣装に切り替えスイッチを付けて」と頼むと、メニュー項目とパラメーターを設定し、衣装の表示を切り替えるアニメーションまで組んでくれます。<br>
変更後はエージェントが設定を読み直し、頼めば Unity で実際に切り替えてスクリーンショットも見せてくれます。<br>
気に入らなければ、取り消せるシーン編集は Unity の Undo で、変更したアセットは編集前に作成したチェックポイントから元に戻せます。

[ダウンロード](#どのバージョンを選べばいい) · [はじめて使う](#はじめて使う) · [外部エージェント向け](#外部エージェント向け)

## ひと言で頼んだ後、エージェントはどう動く？

> このジャケットを衣装メニューに追加して。初期衣装は今のままで。前は着替えて元に戻すと両方の服が重なっていたから、今回は元の衣装に戻すところまで試して、結果を見せて。

どのメニューがどのアニメーションを動かすか、あらかじめ調べておく必要はありません。たとえば、こんな流れで作業を任せられます。

1. **今の設定を調べる。** メニュー、パラメーター、FX のアニメーションを読み取り、各項目がどの服を切り替えるのかを確認します。「プランモード」なら変更を加えずに調査と提案だけを行います。
2. **衣装を追加する。** 実行時は権限設定に従い、衣装メニューに項目を追加します。片方を表示したらもう片方が隠れるようにアニメーションを調整し、承認が必要な操作の前には返事を待ちます。
3. **着替えてから元に戻す。** Gesture Manager が入っていれば、再生モードで初期衣装からジャケットに切り替え、もう一度初期衣装に戻せます。スクリーンショットを頼めば、服が重なっていないか見比べられます。
4. **問題が残ったら原因をたどる。** ジャケットが消えなければ、パラメーターからアニメーションのステート、表示を制御するカーブまでたどり、調整して再テストできます。実行できなかった手順も報告してもらうと、何が未確認か分かります。

## ほかにどんなことを頼める？

| やりたいこと | エージェントができること |
| --- | --- |
| 「再生すると顔が変わってしまう」 | 編集時と再生時のブレンドシェイプの値を比べ、同じシェイプを操作するアニメーションや Modular Avatar のコンポーネントを調べます。 |
| 「眼鏡にスイッチを付けて、ふわっと消えるようにして」 | 表情メニューとパラメーターを編集し、FX のステートと遷移を設定します。透過に対応したマテリアルなら、不透明度のアニメーションも作れます。 |
| 「この衣装をまとめて新しいテクスチャに替えて」 | 変更するマテリアルとスロットを事前に確認し、プロジェクト内のテクスチャを一括で割り当て、結果を一件ずつ読み直します。 |
| 「アップロード前にチェックだけして」 | VRChat SDK のパフォーマンスランクやパラメーター使用量、スクリプトの欠落、参照切れを調べます。パラメーターに関連するメニューやアニメーションも確認できます。 |
| 「部屋に入ると照明がつくようにして」**（2.0 テスト版）** | シーンと UdonSharp スクリプトを編集し、動作をオブジェクトに設定して ClientSim でローカルテストを行います。同期は複数のクライアントで別途確認します。 |

## 内蔵エージェントに長い作業を任せるには？

- **分担する。** 「オーケストレーター」では、メインのエージェントがパラメーターやアニメーションの調査をサブエージェントに任せ、スクリーンショットと報告を見て次の作業を決めます。途中で「元のメニューは変更しないで」と伝えたり、作業を止めたりできます。
- **目標を引き継ぐ。** `/goal` で複数のやり取りにわたる目標を設定できます。バックグラウンドでの実行中に回答や承認が必要になると、作業を止めて返事を待ちます。目標の一時停止や再開もできます。
- **手順を再利用する。** プロジェクトの記憶を確認したり、「スキル一覧」で衣装やアニメーションのスキルを有効にしたり、`.vsk` 形式で手順を読み込んだり書き出したりできます。[スキルの使い方](USER_MANUAL.md#skill-packages-and-path-to-skill)
- **外部ツールと連携する。** フォアグラウンドのチャットでは、内蔵ブラウザーでプラグインの資料を調べたり、権限の範囲内でデスクトップを操作したりできます。「設定 → MCP → クライアント」でサービスを追加して有効にすると、そのツールや資料も使えます。

**内蔵エージェントはまだテスト中で、処理速度の改善に取り組んでいます。** お使いの [MCP クライアントから VRCForge に接続](#ai-と話す場所を選ぶ)することもできます。

## どのバージョンを選べばいい？

普段のアバター改変には **安定版** がおすすめです。通常の Unity シーンを編集したり、VRChat ワールドにスポーン地点や椅子、インタラクション用のスクリプトを設定したりするには **テスト版** を選んでください。v2.0.0-next.1 は公開中です。2.0.0 の正式版はまだリリースされていません。

**Windows x64 用のインストーラーを 1 つと、同じ行の Unity プラグインをダウンロードしてください。** どちらのプラグインもファイル名は同じです。更新するときもアプリとプラグインを一緒に入れ替えてください。

| バージョン | アプリ（どちらか一方） | Unity プラグイン（必須） |
| --- | --- | --- |
| [安定版 v1.12.2](https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.2) · [更新内容](docs/RELEASE_NOTES_1.12.2.md) | [オフライン版](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Offline_Installer_x64.exe) · [オンライン版](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v1.12.2/VRCForge.unitypackage) |
| [テスト版 v2.0.0-next.1](https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-next.1) · [更新内容](docs/RELEASE_NOTES_2.0.0-next.1.md) | [オフライン版](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge_Offline_Installer_x64.exe) · [オンライン版](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge_Web_Installer_x64.exe) | [VRCForge.unitypackage](https://github.com/ayyitong888/VRCForge/releases/download/v2.0.0-next.1/VRCForge.unitypackage) |

テスト版では、通常の Unity 2022.3 と 6.0 のプロジェクトに VRChat SDK は不要です。アバターやワールドを編集する場合は、[VRChat が指定する Unity バージョン](https://creators.vrchat.com/sdk/upgrade/current-unity-version/) を使い、対応する SDK をプロジェクトに導入してください。

## はじめて使う

1. **プロジェクトをバックアップしてから、デスクトップアプリをインストールします。** ダウンロードした `.exe` を実行し、画面の案内に従います。
2. **Unity にプラグインを導入します。** プロジェクトを開き、`Assets → Import Package → Custom Package…` から `VRCForge.unitypackage` を選びます。**Import All** を選び、コンパイルが終わるまで待ちます。接続するプロジェクトごとにこの手順を行ってください。
3. **VRCForge で同じプロジェクトを選びます。** 一覧にない場合は「新規プロジェクト」から `Assets`、`Packages`、`ProjectSettings` が入っているフォルダーを選びます。両方のアプリを開いたまま接続を確認し、改変するアバターを選んでください。

### AI と話す場所を選ぶ

- **普段使っている MCP 対応の AI クライアントで話す場合**は、「設定 → MCP → サーバー」で「外部 Agent に接続」をオンにします。クライアントを選んで「MCP 設定を追加」をクリックし、クライアントを再読み込みします。VRCForge でモデルのキーを再入力する必要はありません。[接続手順](USER_MANUAL.md#external-agent-connectors)
- **VRCForge で直接話す場合**は、「設定 → モデル」でサービスに応じてログインするか API キーを入力し、モデルを選んで接続をテストします。

最初はこんなふうに聞いてみてください。

> このアバターの口の形を変えられるスライダーの名前と今の値を教えて。まだ変更はしないで。

Unity では、このスライダーをブレンドシェイプと呼びます。使いたいものが見つかったら、どう調整したいかを AI に伝えましょう。数値が合っていても、表情がイメージどおりかは Unity で確認してください。

## 編集を元に戻すには？

- **表情の調整やオブジェクトの表示切り替え**など、Unity で完全に元に戻せるシーン編集には **Edit → Undo** を使います。こうした操作ではディスクに個別のバックアップは作成されません。
- **シーンの保存など、それ以外の書き込み**では、初期設定で事前にチェックポイントが作成されます。復元には別途確認が必要です。「設定 → ストレージ → チェックポイントを自動作成」をオフにしている場合は、後で復元できるように編集前に手動で作成してください。[取り消しとチェックポイント](docs/RELEASE_NOTES_1.12.1.md)

## 外部エージェント向け

VRCForge の MCP ツールでシーンやブレンドシェイプの値を調べ、ユーザーの指示に沿ってアバターを編集できます。書き込みはデスクトップアプリ経由で行ってください。アプリが対象プロジェクトを確認し、現在の権限設定を適用して、操作に応じてバックアップを取ります。ブロックされたら、まずツールが返した実行状況と理由を確認します。承認が必要な場合は変更内容をユーザーに説明し、承認を待ってからツールの案内に従ってください。対象が違う場合はプロジェクトを選び直し、拒否された場合は中止します。アプリを介さずにプロジェクトファイルを直接書き換えないでください。

## 使い方と開発資料

[ユーザーマニュアル](USER_MANUAL.md) · [互換性](docs/COMPATIBILITY_MATRIX.md) · [回帰テスト](docs/PRODUCT_REGRESSION_CONTRACT.md) · [最適化](docs/OPTIMIZATION_STRATEGY.md) · [Unity パッケージの作成](packaging/README.md)

ソースからバックエンドを起動するには、リポジトリのルートで次のコマンドを実行します。

```powershell
python -m pip install -r requirements.txt
python dashboard_server.py
```

[コントリビューションガイド](CONTRIBUTING.md) · [行動規範](CODE_OF_CONDUCT.md)

## プライバシーとライセンス

クラウドモデルを使うと、メッセージや作業に必要なプロジェクトの内容が提供元に送信されることがあります。チャットや公開の問い合わせには、秘密鍵や非公開のアセットを貼り付けないでください。

[プライバシー](USER_MANUAL.md#privacy-boundary) · [GPL-3.0-only](LICENSE) · [依存関係](DEPENDENCIES.md) · [NOTICE](NOTICE) · [セキュリティ報告](SECURITY.md)

<div align="center">

![VRCForge — AI Agent + MCP for VRChat Avatar Editing](docs/assets/vrcforge-atelier-banner.png)

[![Stable](https://img.shields.io/github/v/release/ayyitong888/VRCForge?label=stable&style=flat-square)](https://github.com/ayyitong888/VRCForge/releases/latest)
[![License GPL-3.0-only](https://img.shields.io/badge/license-GPL--3.0--only-64748b?style=flat-square)](LICENSE)
![Windows x64](https://img.shields.io/badge/platform-Windows%20x64-0ea5e9?style=flat-square)

[简体中文](README.md) · [English](README.en.md) · **日本語**

**[公式サイト](https://ayyitong888.github.io/VRCForge/ja/)**

</div>

# ひと言で VRChat アバターを改変

笑顔を調整できるアバターなら、AI に「もう少し笑顔にして」と頼むだけで、スライダーを調整してくれます。<br>
調整後は VRCForge が Unity から値を読み取り、指定どおりに変わったかを確認します。<br>
気に入らなければ、Unity を閉じる前に **Edit → Undo** で今回の調整を元に戻せます。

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
- **VRCForge で直接話す場合**は、「設定 → モデル」でサービスに応じてログインするか API キーを入力し、モデルを選んで接続をテストします。**内蔵エージェントはまだテスト中です。** 現在、処理速度の改善に取り組んでいます。

最初はこんなふうに聞いてみてください。

> このアバターの口の形を変えられるスライダーの名前と今の値を教えて。まだ変更はしないで。

Unity では、このスライダーをブレンドシェイプと呼びます。使いたいものが見つかったら、どう調整したいかを AI に伝えましょう。数値が合っていても、表情がイメージどおりかは Unity で確認してください。

## 編集を元に戻すには？

- **表情の調整やオブジェクトの表示切り替え**など、Unity で完全に元に戻せるシーン編集には **Edit → Undo** を使います。こうした操作ではディスクに個別のバックアップは作成されません。
- **シーンの保存など、それ以外の書き込み**では、初期設定で事前にチェックポイントが作成されます。復元には別途確認が必要です。「設定 → ストレージ → チェックポイントを自動作成」をオフにしている場合は、後で復元できるように編集前に手動で作成してください。[取り消しとチェックポイント](docs/RELEASE_NOTES_1.12.1.md)

## 外部エージェント向け

VRCForge の MCP ツールでシーンやブレンドシェイプの値を調べ、ユーザーの指示に沿ってアバターを編集できます。書き込みはデスクトップアプリ経由で行ってください。アプリが対象プロジェクトを確認し、現在の権限設定を適用して、操作に応じてバックアップを取ります。ブロックされたら、まずツールが返した実行状況と理由を確認します。承認が必要な場合は変更内容をユーザーに説明し、承認を待ってからツールの案内に従ってください。対象が違う場合はプロジェクトを選び直し、拒否された場合は中止します。アプリを介さずにプロジェクトファイルを直接書き換えないでください。

## 使い方と開発資料

よく使う手順はスキルとして保存でき、`.vsk` 形式でインポートやエクスポートもできます。[スキルの使い方](USER_MANUAL.md#skill-packages-and-path-to-skill)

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

# Bot を非公開に切り替える手順

対象は、既存のユーザータイマーでコンテナ版を更新している Linux VM です。GitHub に変更を入れても VM の更新プログラムは差し替わりません。Bot のプロセス、名簿、通知先、ネットワーク、既存の秘密情報、台帳は移行中も維持します。別のホストで動く連携ワーカーの更新は対象外です。

## 事前確認

1. 既存の管理経路で、更新タイマーを所有している一般ユーザーとして接続します。対象 VM は次の表示と既存の運用記録を照合して特定します。違う構成なら停止や新規インストールをせず、差分を確認します。
2. レビュー済みの同一コミットから `deploy/pull_cd.py` と `deploy/private_cutover.py` を手元に用意し、リポジトリ直下で実行します。新しいコードを実行する前に、レビューしたコミットのハッシュとファイルを照合してください。作業中は main の更新と VM の再起動を控えます。
3. GitHub で対象組織の **このリポジトリだけ** を選んだ有効期限付き fine-grained personal access token を用意します。Contents と Actions は Read-only、Metadata は標準の読み取り権限のままにします。組織承認が必要な場合は承認済みであることを確認します。期限前に更新を手配します。
4. main から本番に反映してよい担当者の GitHub 数値ユーザー ID を確認します。コミット本文の著者情報は使いません。許可するのは main に push またはマージする人と CI 再実行者です。許可リストは VM にのみ置きます。

```bash
systemctl --user is-active slack-auto-mention-cd.timer
systemctl --user show slack-auto-mention-cd.service -p ActiveState -p ExecStart
docker ps --format '{{.Names}} {{.Status}}' | grep -E '^(slack-auto-mention-bot-1|dcon-minutes-(portal|tunnel)-1) '
sha256sum ~/.local/share/slack-auto-mention/cd/agent/pull_cd.py
```

期待値はタイマーが active、サービスが待機中（inactive）、3コンテナが healthy です。既存エージェントの SHA-256 は `262e81ec71c226d84ff1a44b6d8eb80f6920ce44c5c0ae2c9a51353e326fff66` です。異なる版の上書きは拒否します。

## 1. 公開中に VM で準備

下の変数には承認した数値 ID を入れます。複数人いる場合は `--pusher` を人数分指定します。トークンの入力先は VM の非表示プロンプトだけです。チャット、コマンド引数、環境変数、Git、Actions、Bot 用の runtime.env には入れません。

```bash
read -r -p 'Approved GitHub user ID: ' PUSHER_ID
python3 -I -B deploy/private_cutover.py prepare --pusher "$PUSHER_ID"
```

実行時に `~/.config/slack-auto-mention/delivery-token` を本人専用で保存します。ディレクトリは 0700、ファイルは 0600 です。公開中の保護された main で CI と実ファイル2件を照合し、稼働版との一致を確認します。成功時に更新タイマーだけを一時停止し、従来のエージェントと設定を `~/.local/share/slack-auto-mention/cd/before-private/` に保管します。設定の変更は `private_pushers` の追加だけです。

**次に進める条件は public_preview_ok、files_checked が 2、running と revision の一致、agent が installed、timer が paused のすべてです。** 失敗した場合は公開設定を維持し、表示された原因を解消します。公開中に取得できても、非公開でのアクセス権はまだ未確認です。

## 2. GitHub で非公開にしてから VM で再開

同じリポジトリであることと main の SHA が変わっていないことを確認し、Visibility を Private に変更します。既存の `DEPLOY_TRANSPORT=vm-pull` と `DEPLOY_ENABLED=true` は維持します。同じユーザー、同じ作業ディレクトリで実行します。

```bash
python3 -I -B deploy/private_cutover.py resume
systemctl --user is-active slack-auto-mention-cd.timer
systemctl --user list-timers slack-auto-mention-cd.timer
```

非公開リポジトリから認証して2ファイルを取得し、CI と VM の状態を再確認できると `private_preflight_ok`、`timer=active` になります。想定外の公開状態、認証エラー、CI の不一致があればタイマーは再開しません。自動的に公開へ戻す操作はありません。

次の承認済み main 更新で CI の成功後にタイマーが動いたことを確認します。次の出力で GitHub の対象 SHA、稼働版、コンテナの healthy を照合します。テスト用の Slack・Discord 投稿は不要です。

```bash
journalctl --user -u slack-auto-mention-cd.service -n 12 --no-pager
docker inspect --format '{{.State.Health.Status}} {{index .Config.Labels "org.opencontainers.image.revision"}}' slack-auto-mention-bot-1
```

## 更新の判定と復旧

- 公開時の既定動作は保護された main だけを匿名で参照します。非公開モードでは VM の許可リスト、組織・リポジトリ ID、前進する履歴、固定した CI 定義、最新試行の test と container-delivery-ready の成功を確認します。これは本番反映を制限するもので、GitHub 上のブランチへの直接書き込みまでは制限しません。CI 定義が変わると、レビューした新しいワークフローの Git blob ID に更新係の固定値を差し替えるまで配布を保留します。
- 認証先は api.github.com の対象リポジトリに限定し、リダイレクトとプロキシを拒否します。対象コミットにある通常ファイル bot.py と deploy/container_entrypoint.py のみを取り込みます。ビルド、切り替え、健全性確認、旧イメージ復元には[既存の手順](PULL-CD.md)を使います。
- トークンを更新する場合は、更新タイマーを一時停止して実行中の処理がないことを確認します。古いトークンを失効させ、ファイルを本人専用の別名に退避します。`python3 -I -B deploy/private_cutover.py credential` で新しいトークンを保存し、非公開の場合は `resume` で実際の取得を確認します。設定ファイルや台帳の削除は不要です。
- 中断した場合はタイマー・サービスの状態、設定ファイルとエージェントの組み合わせ、退避先、intent.json と failed.json を調べます。再起動でタイマーが復帰していたら、タイマーだけを止めて実行の終了を確認します。サービスが failed の場合は原因を直してから当該サービスだけを reset-failed します。公開中の移行中止に限り、退避した2ファイルを元の場所へ戻し、旧版のプラン確認後にタイマーを再開できます。非公開化後は公開専用の旧版を起動せず、現在のコンテナを維持して認証や判定条件を復旧します。

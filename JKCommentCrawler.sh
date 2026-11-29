#!/bin/bash

# Cron の設定例
## 毎日 00:01・00:15 (予備)・12:01・12:15 (予備) に実行
# 01 00 * * * sudo -u ubuntu /home/ubuntu/JKCommentCrawler/JKCommentCrawler.sh cron_daily
# 15 00 * * * sudo -u ubuntu /home/ubuntu/JKCommentCrawler/JKCommentCrawler.sh cron_daily
# 01 12 * * * sudo -u ubuntu /home/ubuntu/JKCommentCrawler/JKCommentCrawler.sh cron_daily
# 15 12 * * * sudo -u ubuntu /home/ubuntu/JKCommentCrawler/JKCommentCrawler.sh cron_daily
## 毎日 06:01 に 2〜3 日前分を再収集 (1 日超の障害からの自動復旧用)
# 01 06 * * * sudo -u ubuntu /home/ubuntu/JKCommentCrawler/JKCommentCrawler.sh cron_backfill
## 5分おきに実行
# */5 * * * * sudo -u ubuntu /home/ubuntu/JKCommentCrawler/JKCommentCrawler.sh cron_minutes

# 収集・保存・公開のどこで失敗しても、その終了コードを呼び出し元へ返す
set -Eeuo pipefail

# 自身のスクリプトのフルパスを取得
SCRIPT_PATH="$(readlink -f "$0")"

# スクリプトが存在するディレクトリのパスを取得
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"
cd "${SCRIPT_DIR}"

# ログフォルダがなければ作成
LOG_DIR="${SCRIPT_DIR}/log"
LOG_DATE=$(date +%F)
RUN_MODE=${1:-normal}
case "$RUN_MODE" in
    cron_minutes|cron_daily|cron_backfill|normal) ;;
    *) echo "Unknown run mode: $RUN_MODE" >&2; exit 2 ;;
esac
mkdir -p "${LOG_DIR}/${LOG_DATE}"

# 標準出力と標準エラーを実行単位でまとめ、次の実行で前回の記録が消えるのを防ぐ
RUN_LOG="${LOG_DIR}/${LOG_DATE}/${RUN_MODE}-$(date +%H%M%S)-$$.log"
exec >> "$RUN_LOG" 2>&1
START_SECONDS=$SECONDS
RUN_STAGE=starting
COLLECTION_EXIT=0

# SIGTERM 送信から30秒後には、応答しない子プロセスも含めて強制終了する
## 親コマンドが先に終了しても、監視用シェルを残して timeout の強制終了を有効にする
run_with_timeout() {
    local time_limit=$1
    local command_exit=0
    shift
    timeout --verbose --kill-after=30s "$time_limit" \
        bash -c 'trap "sleep infinity" TERM; "$@" & wait "$!"' bash "$@" &
    local timeout_pid=$!
    # 手動の中断や SIGTERM 受信時でも子プロセスへ SIGTERM を転送し、停止を待ってからロックを解放する
    trap 'trap "" INT TERM; kill -TERM "$timeout_pid" || true; wait "$timeout_pid" || true; exit 130' INT
    trap 'trap "" INT TERM; kill -TERM "$timeout_pid" || true; wait "$timeout_pid" || true; exit 143' TERM
    wait "$timeout_pid" || command_exit=$?
    trap 'exit 130' INT
    trap 'exit 143' TERM
    return "$command_exit"
}

# 収集や公開の非ゼロ終了を Discord へ報告する
## 本体が通知処理に到達する前の失敗も報告するため、本体の詳細通知との重複を許容する
## 通知に失敗した場合も元の終了コードを返す
notify_run_failure() {
    local exit_code=$1
    if [[ "$exit_code" -eq 0 || "$RUN_STAGE" = skipped ]]; then
        return 0
    fi
    # 公開処理で移動した後も、プロジェクトルートから通知モジュールを起動する
    if ! (
        cd "$SCRIPT_DIR" && run_with_timeout 30s "${SCRIPT_DIR}/.venv/bin/python" -m jkcommentcrawler.notify \
            --stage "$RUN_STAGE" --exit-code "$exit_code" --log "$RUN_LOG"
    )
    then
        echo 'Failed to send Discord notification.'
    fi
}

finish_run() {
    local exit_code=$?
    notify_run_failure "$exit_code"
    printf '[%s] END mode=%s stage=%s exit_code=%s elapsed_seconds=%s\n' \
        "$(date --iso-8601=seconds)" "$RUN_MODE" "$RUN_STAGE" "$exit_code" "$((SECONDS - START_SECONDS))"
}
trap finish_run EXIT
trap 'printf "[%s] ERROR stage=%s line=%s\n" "$(date --iso-8601=seconds)" "$RUN_STAGE" "$LINENO"' ERR
trap 'exit 130' INT
trap 'exit 143' TERM
printf '[%s] START mode=%s pid=%s\n' "$(date --iso-8601=seconds)" "$RUN_MODE" "$$"

# 収集から push まで同じロックを保持し、5分を超えた処理と次の cron が重なるのを防ぐ
## 日次収集や2〜3日前分の再収集は毎時0分の収集と重なりやすいため、最大15分待って収集機会を確保する
lock_timeout=0
if [[ "$RUN_MODE" != cron_minutes ]]; then
    lock_timeout=900
fi
RUN_STAGE=lock
echo "Waiting for collection/publication lock (timeout=${lock_timeout}s)."
exec 9> "${LOG_DIR}/crawler.lock"
if ! flock -w "$lock_timeout" 9; then
    RUN_STAGE=skipped
    echo 'Another collection or publication is running. Skipping this run.'
    exit 75
fi
ln -sfn "${LOG_DATE}/$(basename "$RUN_LOG")" "${LOG_DIR}/latest-${RUN_MODE}.log"

# 前日以前の実行ログは圧縮し、今日を含む14日分だけを残す
## ロック取得後に実行するため、日付をまたいで動いている収集のログを圧縮することはない
RUN_STAGE=log_rotation
oldest_log_date=$(date -d '13 days ago' +%F)
for log_day_dir in "${LOG_DIR}"/20??-??-??; do
    [[ -d "$log_day_dir" ]] || continue
    log_day=$(basename "$log_day_dir")
    if [[ "$log_day" < "$oldest_log_date" ]]; then
        find "$log_day_dir" -maxdepth 1 -type f \( -name '*.log' -o -name '*.log.gz' \) -delete
        rmdir "$log_day_dir" 2>/dev/null || true
    elif [[ "$log_day" < "$LOG_DATE" ]]; then
        # 日付をまたいで書き込み中のログを潰さないよう、更新から5分以上経ったものだけ圧縮する
        find "$log_day_dir" -maxdepth 1 -type f -name '*.log' -mmin +5 -exec gzip -- {} +
    fi
done

# 最新の日次ログなどが圧縮された場合は、参照先も圧縮済みファイルへ更新する
for latest_log in "${LOG_DIR}"/latest-*.log; do
    [[ -L "$latest_log" ]] || continue
    latest_target=$(readlink "$latest_log")
    if [[ ! -e "$latest_log" && -f "${LOG_DIR}/${latest_target}.gz" ]]; then
        ln -sfn "${latest_target}.gz" "$latest_log"
    fi
done

# 障害時に、実際に使われた通信ライブラリの版を確認できるようにする
"${SCRIPT_DIR}/.venv/bin/python" -u -c \
    'import sys; from importlib.metadata import version; print("Python {}, ndgr-client {}, curl-cffi {}, NX HTTP/1.1".format(sys.version.split()[0], version("ndgr-client"), version("curl-cffi")))'
current_time=$(date +"%Y/%m/%d %H:%M")
RUN_STAGE=collection

# JKCommentCrawler を実行
# 一部チャンネルの失敗でも保存できた分は公開する
## 通信ライブラリが応答を返さなくても、30分で収集を終了して保存済みログの公開へ進む
## timeout は子プロセスにも SIGTERM を送り、30秒後にグループ全体を強制終了する
# Cron（5分ごと）
if [[ $RUN_MODE = 'cron_minutes' ]]; then

    # 今日分の JKCommentCrawler を実行
    echo 'JKCommentCrawler.sh (Cron minutes)'
    run_with_timeout 30m "${SCRIPT_DIR}/.venv/bin/python" -u -m jkcommentcrawler all "$(date +%Y/%m/%d)" --save-dataset-structure-json \
        || COLLECTION_EXIT=$?

# Cron（1日ごと）
elif [[ $RUN_MODE = 'cron_daily' ]]; then

    # 前日分の JKCommentCrawler を実行（取りこぼし防止）
    ## --force パラメータを付けると、以前取得したログよりサイズが小さくても強制的に保存する
    ## ニコ生の実況番組の放送終了後にスパム判定されたコメント (特に AA) がごっそり削除されることがあり、
    ## それによって新しいログが保存されなくなる事態を避ける
    echo 'JKCommentCrawler.sh (Cron daily)'
    run_with_timeout 30m "${SCRIPT_DIR}/.venv/bin/python" -u -m jkcommentcrawler all "$(date -d '-1 day' +%Y/%m/%d)" --save-dataset-structure-json --force \
        || COLLECTION_EXIT=$?

# Cron（2〜3日前分の再収集）
elif [[ $RUN_MODE = 'cron_backfill' ]]; then

    # 2日前・3日前分の JKCommentCrawler を実行（1日超の障害からの自動復旧）
    ## --force は両方の取得元が正常に取得できたチャンネルにだけ効き、片側欠損時は既存のサイズ保護が働く
    echo 'JKCommentCrawler.sh (Cron backfill)'
    backfill_base_date=$(date +%F)
    for days_ago in 2 3; do
        target_date=$(date -d "${backfill_base_date} -${days_ago} day" +%Y/%m/%d)
        echo "Backfilling comments for ${target_date} (${days_ago} days ago)."
        day_exit=0
        run_with_timeout 30m "${SCRIPT_DIR}/.venv/bin/python" -u -m jkcommentcrawler all "$target_date" --save-dataset-structure-json --force \
            || day_exit=$?
        if [[ "$day_exit" -ne 0 && "$COLLECTION_EXIT" -eq 0 ]]; then
            COLLECTION_EXIT=$day_exit
        fi
    done

# 通常実行
else
    echo 'JKCommentCrawler.sh (Normal)'
    run_with_timeout 30m "${SCRIPT_DIR}/.venv/bin/python" -u -m jkcommentcrawler all "$(date +%Y/%m/%d)" --save-dataset-structure-json \
        || COLLECTION_EXIT=$?
fi
if [[ "$COLLECTION_EXIT" -eq 0 ]]; then
    echo 'Collection completed successfully.'
else
    echo "Collection finished with errors (exit_code=${COLLECTION_EXIT}). Publishing saved logs."
fi

# Hugging Face (KakologArchives) に commit & push する
# デフォルトでは前回のコミットに上書き追記し、コミット数を削減する
# 前回のコミットメッセージが Add kakolog until 20xx/xx/xx 00:00 or 12:00 の時だけ、前回コミットを上書きせずそのままコミットする
# こうすることで、1日に2回は必ずコミットされるようになる
RUN_STAGE=commit
cd "${SCRIPT_DIR}/kakolog/"
last_commit_message=$(git log -1 --pretty=%B)
# 強制終了で残った保存途中の一時ファイルは、コミット対象から外す
## LFS フィルターやフックの待機が続く場合も、各コマンドを5分で終了してロックを解放する
run_with_timeout 5m git add -- . ':(exclude,glob)**/.*.nicojk.*' ':(exclude,glob).dataset_structure.json.*'
if git diff --cached --quiet; then
    echo 'No changes to commit. Publishing existing commits.'
elif [[ $last_commit_message == *"00:00" ]] || [[ $last_commit_message == *"12:00" ]]; then
    run_with_timeout 5m git commit -m "Add kakolog until ${current_time}"
else
    run_with_timeout 5m git commit -m "Add kakolog until ${current_time}" --amend --date=now
fi
# Hugging Face への push が完了した場合だけ、ローカルの LFS キャッシュを削除する
## この作業ディレクトリでは過去バージョンをローカルで checkout しないため、
## LFS オブジェクトはリモートに送信済みなら都度ダウンロードできる履歴として扱う
RUN_STAGE=push
# git-lfs と転送エージェントを含めて10分に制限し、失敗時は次の cron で再公開する
if run_with_timeout 10m git push -f; then
    # 現在 checkout 中のファイルに対応する LFS キャッシュも削除対象に含める
    ## 作業ツリー上の .nicojk 実ファイルは残るため、ローカルバックアップとしての役割は維持される
    RUN_STAGE=lfs_prune
    run_with_timeout 5m git lfs prune --force
else
    push_exit=$?
    echo 'Failed to push kakolog to Hugging Face.'
    exit "$push_exit"
fi
RUN_STAGE=completed
if [[ "$COLLECTION_EXIT" -ne 0 ]]; then
    RUN_STAGE=collection
    exit "$COLLECTION_EXIT"
fi

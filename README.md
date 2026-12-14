# Calendar-Mega

メガ・ウルトラギガ (@mega_urtr) の IRIAM 配信カレンダー。

GitHub Actions が15分ごとにポストを確認し、IRIAM配信リンク
(https://web.iriam.app/s/live/...) を含む新しいポストがあったら
配信タイトルとポスト時刻を calendar.ics に追加する。無ければ何もしない。

## iPhoneカレンダーへの登録

設定 → カレンダー → アカウント → アカウントを追加 → その他 →
照会するカレンダーを追加、で次のURLを入力する。

webcal://raw.githubusercontent.com/Unofficial-site/Calendar-Mega/main/calendar.ics

## 仕組み

- 取得元: FxTwitter API v2 (無料・認証なし)。失敗時は FxTwitter / FixupX の
  RSS、X公式の埋め込みタイムライン (syndication)、RSSHub、Nitter の順に
  フォールバックする。どれか1つ生きていれば動く
- 判定: ポスト本文に web.iriam.app/s/live/ が含まれるか
- タイトル: ポスト内の隅付き括弧の中身。無ければ本文1行目、それも無ければ固定文
- 重複防止: post_id で判定 (data.json)
- 取得に失敗した回は警告のみで正常終了し、15分後の次回に再試行する。
  追加はポスト時刻で記録するので、遅れて検知しても時刻は正確
- 公開リポジトリの定期実行は60日無活動で無効化されるため、
  新規ポストが30日以上ない場合は月1回ハートビートをコミットする

## ファイル

- main.py: 取得・判定・カレンダー生成
- data.json: 検知済みポストの一覧とメタ情報
- calendar.ics: 購読用カレンダー
- .github/workflows/main.yml: 15分ごとの定期実行

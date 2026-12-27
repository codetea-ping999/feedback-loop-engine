# feedback-loop-engine

[English](README.md) · [設計と受け入れ基準](docs/phase1.md)

推薦した動画のうち、実際に画面に出たのはどれか。その後に何が起きたか。候補、表示、反応を別々にSQLiteへ記録し、過去の履歴から後の反応をどこまで予測できるか調べる研究用ベースラインです。

![候補3件のうち1件だけを表示し、クリックを記録。評価は全ユーザー共通の時点で履歴を分割します。](docs/trace.svg)

## 合成データで試す

Python 3.11以上とBashを使います。デモは標準ライブラリだけで動きます。

```bash
git clone https://github.com/codetea-ping999/feedback-loop-engine.git
cd feedback-loop-engine
export PYTHONPATH=src
export FEEDBACK_LOOP_DB="$PWD/feedback_loop.sqlite3"
python3 -m feedback_loop_engine.demo seed
python3 -m feedback_loop_engine.demo recommend --user user-0 --k 3
python3 -m feedback_loop_engine.demo evaluate
```

初回は架空の動画36件と、表示と反応の組48件を登録します。カタログに動画があれば追加は0件です。`recommend` はカテゴリの好み、人気、新しさなどで並べた候補3件を出力し、表示履歴は増やしません。

## 表示と反応を記録する

[APIの起動とcurlの例](README.md#local-api-and-development-tools)を同じシェルで実行すると、デモと同じDBを使えます。

1. `POST /recommendations` の応答から `request_id` と各候補の `video_id` を取得します。
2. 実際に表示した動画だけを `POST /impressions` の `video_ids` に渡します。
3. 同じユーザー、リクエスト、動画に対する `click`、`like`、`skip` を `POST /feedback` に送ります。次の推薦に反映されます。

## 評価の読み方と制限

クリックと「いいね」が計5件以上必要です。全員の肯定的な反応を時系列に並べ、先頭80%（端数切り捨て）の末尾を境界にします。その時点の動画と履歴で順位を計算し、その後の肯定的な反応のうち、境界時点で公開済みかつ本人がまだ反応していない動画を正解とします。

既定の上位5件について、Recallは正解を拾えた割合、NDCGは正解が上位にあるほど高くなる指標、カバレッジは推薦に登場した動画の割合です。表示の偏りや履歴不足の影響を受けます。合成データは動作確認用で、実環境の推薦品質や満足度への因果効果は示せません。

APIはローカル開発向けです。認証、利用制限、保持期間の管理はありません。外部公開を避け、適切な同意と保護措置なしに実際の利用履歴を投入しないでください。

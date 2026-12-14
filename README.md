# 📦 Inventory Manager（備品管理アプリ）

[![CI](https://github.com/TechCat-Hello/inventory-app/actions/workflows/ci.yml/badge.svg)](https://github.com/TechCat-Hello/inventory-app/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Django](https://img.shields.io/badge/Django-5.2_LTS-092E20?logo=django&logoColor=white)](https://www.djangoproject.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

個人開発で制作したDjango製の備品管理アプリです。
ログイン機能、ユーザー管理や備品の貸出・返却機能、貸出状況の可視化を備えています。

---

## 🌐 アプリURL（本番環境）

🔗 https://inventory-app-x0qh.onrender.com

---

## 👤 利用可能なユーザー（デモ用）

| 種別         | ユーザー名          | パスワード     |
|--------------|---------------------|----------------|
| 管理ユーザー | `demo_admin_user`   | `demo1234`     |
| 一般ユーザー | `demo_user`         | `DemoPass2025` |

※ 管理ユーザーはアプリ内の管理機能にアクセス可能ですが、Django管理画面へのアクセスはスーパーユーザーのみに制限されています。

---

## 🔒 本番環境での制限事項

- **新規登録はできません**
  → 「本番環境では新規登録できません。」と表示されます。

- **パスワードリセットは無効化されています**
  → 入力したメールアドレス宛にリセットメールは送信されません。

---

## 🛠 主な機能

- ユーザー登録・ログイン（※本番では制限あり）
- ユーザー種別によるダッシュボードの切り替え
  - **管理者**：全ユーザーの貸出状況の把握、貸出履歴の絞り込みと出力
  - **一般ユーザー**：全備品の閲覧・貸出。備品の編集・削除は自分が登録したものに限る
- 備品のCRUD（作成・更新・削除）
- 備品の検索（備品名・カテゴリ・説明）と在庫有無での絞り込み
- 貸出・返却管理（貸出個数・返却予定日の指定、**1個ずつの部分返却に対応**）
- 月別の推移グラフ
  - 管理者：①月別貸出実績（品目別の積み上げ棒） ②月末時点の稼働率 ③月別の延滞件数
  - 一般ユーザー：月別貸出実績（品目別の積み上げ棒）と、返却期限までの残日数
- 貸出履歴の CSV / Excel / PDF 出力（一般ユーザー・管理者ともに使用可能）
  - 管理者側は**画面で絞り込んだ条件がそのまま出力にも反映**されます

---

## 💡 設計上のポイント

### 在庫数を保存せず、イベントから導出する

このアプリでは **「現在の在庫数」をどこにも保存していません**。
保存するのは次の3つの事実だけで、空き数・未返却数・稼働率はすべてそこから計算します。

| 保存するもの | 内容 |
|---|---|
| `InventoryItem.total_quantity` | 保有している総数。貸出・返却では変化しない |
| `Rental.quantity` | 借りた数。**返却しても減らさない**（履歴として不変） |
| `ReturnLog` | 1件ごとの返却イベント |

```
空き数   = 保有総数 − Σ(貸出数) + Σ(返却数)
未返却数 = 貸出数 − Σ(その貸出に紐づく返却数)
```

貸出のたびにカウンタを増減させる作りにすると、**過去の月のグラフが返却のたびに書き換わります**。
「2026年1月に何個貸し出したか」は確定した事実のはずなのに、後から返却すると減ってしまうためです。
不変のイベントだけを残すことで、過去の集計値が動かないこと、部分返却を正しく表現できることの両方を満たしています。

導出のロジックは [`inventory/selectors.py`](inventory/selectors.py) にまとめ、相関サブクエリで1クエリに収めています。

### 同時貸出による在庫のマイナスを防ぐ

残り1個の備品を2人が同時に借りようとすると、在庫チェックと保存の間に割り込みが起きます。
`select_for_update()` で対象行をロックし、ロック取得後に空き数を数え直してから保存しています
（[`inventory/views.py`](inventory/views.py) の `rental_create`）。

### グラフデータのエスケープ

品目名は一般ユーザーが自由に入力でき、その名前は管理者のグラフにも載ります。
Pythonの `repr` をそのままJavaScriptに埋めると、品目名経由で管理者のブラウザ上にスクリプトを実行できてしまうため
（保存型XSS・権限昇格）、`json_script` を通しています。

---

## 📸 スクリーンショット

### ログイン画面

アプリケーションの入口として、ユーザー認証を行うログイン画面です。
ログイン後は、ユーザーの権限に応じて **一般ユーザーダッシュボードまたは管理者ダッシュボードにリダイレクト** されます。
※本番環境では新規登録は無効化されています。

![ログイン画面](screenshots/login.png)

### 1. 貸出一覧表（一般ユーザーダッシュボード上部）

自分が借りている備品を一覧表示します。
「未返却 / 貸出数」で部分返却の状況が分かり、返却予定日のセルには残日数のバッジを表示します（延滞・期限間近は色で区別）。
表の下には CSV / Excel / PDF のダウンロードボタンを置いています。

![貸出一覧表＋出力ボタン](screenshots/user_rental_export_buttons.png)

### 2. 月別貸出実績グラフ（一般ユーザーダッシュボード下部）

自分がその月に何をどれだけ借りたかを、品目別の積み上げ棒で表示します。
**借りた月に計上するため、返却しても過去の月の値は変わりません。**
表示は直近12か月ですが、集計にはそれ以前の貸出も含まれます。

![月別貸出実績グラフ](screenshots/user_rentals_charts.png)

### 管理者ダッシュボード

全ユーザーを対象とした3種類のグラフを表示します。

| グラフ | 種類 | 見ているもの |
|---|---|---|
| ①月別 貸出実績 | 積み上げ棒 | その月に何個貸し出したか（フロー） |
| ②月末時点の稼働率 | 折れ線 | 各月末に何割が貸出中だったか（ストック） |
| ③月別 延滞件数 | 面グラフ | 各月末に期限超過が何件あったか |

フロー（期間内に起きた量）とストック（ある時点の残高）を分けており、①は確定すると動かない値、②③は月末時点で数え直す値です。

#### ① 月別 貸出実績（フロー）

その月に何をどれだけ貸し出したかを、品目別の積み上げ棒で表示します。
**借りた月に計上するため、あとから返却されても過去の月の値は動きません。**
色数を超える品目は実績の少ない順に「その他」へまとめます。

![月別貸出実績グラフ（管理者）](screenshots/admin_chart_flow.png)


#### ② 月末時点の稼働率（ストック）

各月末の時点で、保有数のうち何割が貸出中だったかを品目別の折れ線で表示します。
貸出・返却を時系列のイベントとして積算して月末残高を求めるため、過去の月を再計算しても同じ値になります。

![月末時点の稼働率グラフ](screenshots/admin_chart_utilization.png)


#### ③ 月別 延滞件数

各月末の時点で返却予定日を過ぎており、かつ未返却が残っていた貸出の件数です。
台数ではなく件数で数えています（督促の手間は貸出1件あたりで発生するため）。

![月別延滞件数グラフ](screenshots/admin_chart_overdue.png)


### 全ユーザーの貸出履歴一覧（絞り込み・出力機能付き）

管理者ダッシュボードから遷移できる、全ユーザーの貸出履歴ページです。

- ユーザー・備品・ステータス・貸出日の範囲で絞り込み
- 絞り込んだ条件のまま CSV / Excel / PDF でダウンロード
- 絞り込みの選択肢には、貸出実績のあるユーザー・備品だけを表示

![全ユーザーの貸出履歴](screenshots/rental_history_admin_view.png)

### 備品一覧画面（一般ユーザー）

全備品を一覧表示し、備品名・カテゴリ・説明からキーワード検索できます。
貸出可能数が0の備品は「在庫なし」と表示し、貸出ボタン自体を出しません。

![備品一覧画面](screenshots/rentable_items_list.png)

### 備品詳細画面（一般ユーザー）

貸出可能数・貸出中・保有総数を並べて表示します。いずれも保存値ではなく、貸出・返却イベントからの導出値です。

![備品詳細画面](screenshots/item_detail.png)

### 貸出申請フォーム（一般ユーザー）

貸出する個数と返却予定日を入力します。
貸出可能数を画面に表示し、入力欄の上限にも設定しているため、超過した数を入力して初めてエラーに気づく、という状態になりません。

![貸出申請フォーム](screenshots/item_rental_registration_form.png)

### データ出力機能　一例（PDF）

CSV・Excel・PDF の3形式は同じ列構成で出力されます。

```
（管理者）ユーザー名 / 備品名 / 数量 / 未返却 / 貸出日 / 返却予定日 / 返却日 / ステータス
（一般）  備品名 / 数量 / 未返却 / 貸出日 / 返却予定日 / 返却日 / ステータス
```

Excel では日付を文字列ではなく日付セルとして書き込んでいるため、ダウンロード後にそのまま並べ替え・絞り込みができます。

![管理者用レンタル履歴PDF](screenshots/admin_pdf.png)

---

## ⚙️ 使用技術

- Python 3.13
- Django 5.2（LTS）
- PostgreSQL（Docker / 本番で使用）
- Bootstrap 5 / HTML / CSS（フロントエンド）
- Chart.js 4.4（グラフ描画）
- openpyxl（Excel出力） / WeasyPrint（PDF出力）
- Docker（開発環境およびPostgreSQLコンテナ含む）
- Render（アプリのデプロイ）
- Supabase（PostgreSQLのホスティング）

---

## 🧪 テスト

```bash
python manage.py test
```

セキュリティ（権限・XSS）、排他制御、集計の境界条件、環境差で表面化する不具合を中心に23件あります。
網羅よりも「なぜそれを固定する必要があるのか」を説明できるものに絞っています。

### CI

`main` への push と Pull Request で [GitHub Actions](.github/workflows/ci.yml) が以下を実行します。

| ステップ | 内容 |
|---|---|
| `makemigrations --check` | マイグレーションの作り忘れを検出 |
| `check --deploy` | 本番設定のセキュリティチェック |
| `test` | テスト23件 |

テストは**本番と同じ PostgreSQL** で実行しています。
行ロック（`SELECT ... FOR UPDATE`）のテストは SQLite では意味を持たないため自動的にスキップされますが、
CI では実際に実行されます。

---

## 📊 データベース設計（ER図）

本アプリケーションのデータベース構造は以下の通りです。

### ER図

画像ではなく Mermaid で記述しています。カラム名を変更したときに図だけ古くなることを避けるためで、
実際に `quantity` → `total_quantity` の改名時にそれが起きました。

図には主キー・外部キーと、設計の要になる数量カラムだけを載せています。全カラムは下の表を参照してください。

```mermaid
erDiagram
    User ||--o| Profile : "has"
    User ||--o{ InventoryItem : "added_by（登録）"
    User ||--o{ Rental : "user（借用）"
    User |o--o{ ReturnLog : "returned_by（返却処理・NULL可）"
    InventoryItem ||--o{ Rental : "item"
    Rental ||--o{ ReturnLog : "rental"

    User {
        bigint id PK
        varchar username
    }

    Profile {
        bigint id PK
        bigint user_id FK "OneToOne"
    }

    InventoryItem {
        bigint id PK
        bigint added_by_id FK
        int total_quantity "保有総数（不変）"
    }

    Rental {
        bigint id PK
        bigint item_id FK
        bigint user_id FK
        int quantity "借りた数（不変）"
    }

    ReturnLog {
        bigint id PK
        bigint rental_id FK
        bigint returned_by_id FK "NULL可"
        int returned_quantity "返却した数"
    }
```

空き数・未返却数はカラムとして持たず、`InventoryItem.total_quantity`、`Rental.quantity`、`ReturnLog` から導出します。

### テーブル構成

**User（ユーザー）**

Django標準の認証ユーザーテーブル

| カラム名 | 型 | 説明 |
|---------|-----|------|
| id | INTEGER | 主キー |
| username | VARCHAR | ユーザー名 |
| email | VARCHAR | メールアドレス |
| password | VARCHAR | ハッシュ化されたパスワード |
| is_staff | BOOLEAN | スタッフ権限 |
| date_joined | DATETIME | 登録日時 |

---

**Profile（プロフィール）**

ユーザーの追加情報

| カラム名 | 型 | 説明 |
|---------|-----|------|
| id | INTEGER | 主キー |
| user_id | INTEGER | 外部キー → User |
| is_admin | BOOLEAN | 管理者フラグ |
| department | VARCHAR | 部署名 |

---

**InventoryItem（備品）**

備品情報

| カラム名 | 型 | 説明 |
|---------|-----|------|
| id | INTEGER | 主キー |
| name | VARCHAR | 備品名 |
| category | VARCHAR | カテゴリ |
| total_quantity | INTEGER | **保有総数**（貸出・返却では変化しない） |
| location | VARCHAR | 保管場所 |
| description | TEXT | 説明 |
| is_available | BOOLEAN | 一覧に表示して貸出を受け付けるか |
| created_at | DATETIME | 作成日時 |
| updated_at | DATETIME | 更新日時 |
| added_by_id | INTEGER | 外部キー → User（登録者） |

> 現在の空き数はカラムとして持たず、`total_quantity − 貸出中数` で導出します。

---

**Rental（貸出記録）**

備品の貸出情報

| カラム名 | 型 | 説明 |
|---------|-----|------|
| id | INTEGER | 主キー |
| item_id | INTEGER | 外部キー → InventoryItem |
| user_id | INTEGER | 外部キー → User（借用者） |
| quantity | INTEGER | **借りた数**（返却しても減らさない） |
| rental_date | DATETIME | 貸出日時 |
| expected_return_date | DATE | 返却予定日 |
| return_date | DATE | 全数の返却が完了した日（NULL可） |
| status | VARCHAR | ステータス（borrowed/returned） |

> 未返却数は `quantity − 紐づく ReturnLog の合計` で導出します。

---

**ReturnLog（返却履歴）**

備品の返却履歴

| カラム名 | 型 | 説明 |
|---------|-----|------|
| id | INTEGER | 主キー |
| rental_id | INTEGER | 外部キー → Rental |
| returned_by_id | INTEGER | 外部キー → User（返却処理者） |
| returned_quantity | INTEGER | 返却個数 |
| returned_at | DATETIME | 返却日時 |

### リレーションシップ

```
User (1) ── (1) Profile
User (1) ──< (0..N) InventoryItem (added_by)
User (1) ──< (0..N) Rental (user)
User (1) ──< (0..N) ReturnLog (returned_by)
InventoryItem (1) ──< (0..N) Rental
Rental (1) ──< (0..N) ReturnLog
```

---

## 📁 ローカルでのセットアップ（仮想環境を使う場合）

```bash
git clone https://github.com/TechCat-Hello/inventory-app.git
cd inventory-app
python -m venv venv
source venv/bin/activate  # Windowsの場合: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env       # SECRET_KEY のみ設定すれば動きます
python manage.py migrate
python manage.py runserver
```

`DATABASE_URL` を設定しない場合は SQLite（`db.sqlite3`）にフォールバックするため、
PostgreSQL を用意しなくても動作確認できます。

## 🐳 Docker を使用したセットアップ

Docker を使用してアプリを起動するには以下を実行してください。

```bash
git clone https://github.com/TechCat-Hello/inventory-app.git
cd inventory-app
docker compose up --build
```

初回起動後にマイグレーションと管理ユーザー作成を行います：
```bash
docker compose exec web python manage.py migrate
docker compose exec web python manage.py createsuperuser
```

## 🌐 アプリへのアクセス
アプリ本体: http://localhost:8000
管理画面: http://localhost:8000/admin/

## 🌱 デモ用データの作成

グラフは直近12か月を表示するため、データがないと空のまま表示されます。
以下のコマンドで、実行した日を基準に過去12か月分の貸出・返却データを作成できます。

```bash
# 作成される件数を確認する（書き込みはしない）
python manage.py seed_demo_data --dry-run

# 実際に作成する
python manage.py seed_demo_data
```

3つのグラフすべてに値が出るよう、返却済み・未返却・期限超過の貸出を配分して作成します。
同じ品目で貸出期間が重ならないように調整するため、稼働率が100%を超えることはありません。

既存のデータは変更しません。作成した貸出のIDは `.seed_demo_data.json` に記録され、
次のコマンドで元に戻せます。

```bash
python manage.py seed_demo_data --undo
```

| オプション | 内容 |
|---|---|
| `--months N` | さかのぼる月数（既定: 12） |
| `--per-month N` | 1か月あたりの貸出件数の目安（既定: 6） |
| `--seed N` | 乱数シード。同じ値を指定すると同じデータになる |
| `--dry-run` | 作成せず件数だけ表示する |
| `--undo` | 作成した貸出を削除する |

### 古い未返却分の整理

未返却のまま残っている古い貸出は、どの月末の時点でも「貸出中」かつ「延滞」として
数えられます。そのため稼働率と延滞件数のグラフが、12か月すべて同じ値の直線になります。

以下のコマンドで、表示期間より前に貸し出された未返却分に返却記録を追加できます。
返却日は貸出日から30〜200日後の範囲に散らすため、グラフに増減が出ます。

```bash
python manage.py close_stale_rentals --dry-run   # 対象の一覧を確認する
python manage.py close_stale_rentals             # 実行する
python manage.py close_stale_rentals --undo      # 元に戻す
```

対象の範囲は `--before YYYY-MM-DD` で変更できます。既定はグラフの表示期間の開始日です。
貸出数や貸出日は変更せず、`status` と `return_date` だけを書き換えます。

## 📦 依存管理（requirements の管理）

このプロジェクトは依存関係を以下のように管理しています：

- **`requirements.in`**：宣言的な依存定義（メインの依存とバージョン範囲）
- **`requirements.txt`**：`pip-compile` で自動生成されるロック済み依存ファイル（全依存と推移的依存を固定化）

### 依存を更新する手順

1. `requirements.in` で新しいパッケージを追加、またはバージョン範囲を変更します
2. 以下のコマンドで `requirements.txt` を再生成します：
    ```bash
    python -m pip install pip-tools
    pip-compile requirements.in --output-file=requirements.txt
    ```
3. 再生成された `requirements.txt` をコミットして、本番へデプロイします

### 更新を反映してローカル環境にインストール

```bash
pip install -r requirements.txt
```

**本番環境では常にロック済みの `requirements.txt` を使用してください。** これにより、再デプロイ時に依存バージョンが予期せず変わることを防ぎます。

---

## ⚙️ 環境変数の設定
このアプリでは環境変数を `.env` ファイルで管理しています。
以下の手順で `.env` ファイルを設定してください。

1. プロジェクトルートにある `.env.example` をコピーします：
    ```bash
    cp .env.example .env
    ```

2. `.env` を開いて、以下の項目を必要に応じて修正してください：

- `SECRET_KEY`：Djangoのシークレットキー
- `DEBUG`：本番環境では `False` にしてください
- `ALLOWED_HOSTS`：本番では Render などのドメインを追加
- `DATABASE_URL`：SupabaseなどのDB接続情報（本番環境のみ必要）
- メール送信設定（必要な場合のみ有効化）

---

## License
This project is licensed under the MIT License.
See the [MIT License](./LICENSE) file for details.

ただし `static/fonts/` に同梱しているフォントは対象外です。
Noto Sans CJK JP は **SIL Open Font License 1.1** で配布されています。
詳細は [static/fonts/README.md](./static/fonts/README.md) を参照してください。

## 📮 Author
TechCat
GitHub: https://github.com/TechCat-Hello

import boto3
import feedparser
import hashlib
import os
import json
import re
import uuid
from datetime import datetime
import requests
from bs4 import BeautifulSoup
from botocore.config import Config

def lambda_handler(event, context):
    print("Lambda function started")
    print(f"Environment variables: S3_BUCKET={os.environ.get('S3_BUCKET')}, TABLE_NAME={os.environ.get('TABLE_NAME')}, AGENTCORE_ARN={os.environ.get('AGENTCORE_ARN')}")
    
    try:
        # RSSフィード取得
        print("Fetching RSS feed...")
        feed = feedparser.parse('https://aws.amazon.com/jp/blogs/news/feed/')
        print(f"RSS feed fetched, {len(feed.entries)} entries found")
    except Exception as e:
        print(f"Error fetching RSS feed: {str(e)}")
        return {'statusCode': 500, 'body': f'RSS fetch error: {str(e)}'}
    
    # 週刊AWS記事フィルタリング
    weekly_articles = [
        entry for entry in feed.entries 
        if any('週刊AWS' in str(category) for category in entry.get('tags', []))
    ]
    
    if not weekly_articles:
        print("No weekly articles found")
        return {'statusCode': 200, 'body': 'No weekly articles found'}
    
    # 新しい記事のみ処理
    new_articles = []
    for article in weekly_articles[:5]:  # 最新5件をチェック
        # タイトルと日付でユニークIDを生成
        article_date = datetime(*article.published_parsed[:6]).strftime('%Y-%m-%d')
        article_id = hashlib.md5(f"{article.title}_{article_date}".encode()).hexdigest()
        if not is_article_processed(article_id):
            new_articles.append((article, article_id))
    
    if not new_articles:
        print("No new articles to process")
        return {'statusCode': 200, 'body': 'No new articles to process'}
    
    # 各記事を処理（1記事ずつ処理してデバッグ）
    processed_articles = []
    for i, (article, article_id) in enumerate(new_articles):
        print(f"Processing article {i+1}/{len(new_articles)}: {article.title}")
        try:
            summaries = generate_summaries(article)
            create_article_page(article, summaries)
            mark_article_processed(article_id)
            processed_articles.append(article)
            print(f"Successfully processed: {article.title}")
        except Exception as e:
            print(f"Error processing {article.title}: {str(e)}")
            continue
    
    # インデックスページ更新（すべての週刊AWS記事を表示）
    update_index_page(weekly_articles)
    
    # CloudFrontキャッシュを削除
    invalidate_cloudfront_cache()
    
    # 結果をSNSで通知
    send_sns_notification(len(processed_articles), len(new_articles))
    
    return {'statusCode': 200, 'body': f'Processed {len(processed_articles)} articles'}

def call_agentcore_agent(content, audience):
    config = Config(read_timeout=1800)
    bedrock_agentcore = boto3.client('bedrock-agentcore', config=config)
    session_id = f'session_{hashlib.md5(f"{content}_{audience}".encode()).hexdigest()}'
    
    prompts = {
        "初心者": f"元のタイトルをそのまま使用し、「はじめに」セクションは作らず、直接「### トピック名」から始めてください。専門用語を避けて初心者向けに説明してください。\n\n記事内容: {content}",
        "中級者": f"元のタイトルをそのまま使用し、「はじめに」セクションは作らず、直接「### トピック名」から始めてください。アップデート内容、メリット、導入方法、注意点を中級者向けに説明してください。\n\n記事内容: {content}"
    }
    
    prompt = prompts.get(audience, prompts["初心者"])
    
    payload = json.dumps({
        "prompt": content,
        "audience": audience
    })
    
    try:
        print(f"Calling AgentCore for {audience} audience, content length: {len(content)}")
        response = bedrock_agentcore.invoke_agent_runtime(
            agentRuntimeArn=os.environ['AGENTCORE_ARN'],
            runtimeSessionId=session_id,
            payload=payload
        )
        
        response_body = response['response'].read()
        response_str = response_body.decode('utf-8')
        
        # AgentCoreからの文字列レスポンスを処理
        print(f"DEBUG: response_str length: {len(response_str)}")
        print(f"DEBUG: response_str first 500 chars: {response_str[:500]}")
        
        # 文字列からAgentResultのテキストを抽出
        # 実際の形式: "'text': 'テキスト内容'}]"
        match = re.search(r"'text': '([^']*(?:\\'[^']*)*)'\}\]", response_str)
        if match:
            print(f"DEBUG: Regex match found, extracted length: {len(match.group(1))}")
            # エスケープされた文字を元に戻す
            result = match.group(1).replace('\\n', '\n').replace('\\\'', "'").replace('\\\\', '').replace('\\', '')
        else:
            print("DEBUG: No regex match found, using full string")
            result = response_str
        
        print(f"AgentCore response type: {type(result)}, length: {len(str(result))}")
        print(f"Response preview: {str(result)[:200]}...")
        
        return result
    except Exception as e:
        print(f"Error calling AgentCore for {audience}: {str(e)}")
        return f'AgentCore呼び出しエラー: {str(e)}'

def get_full_article_content(article_url):
    """記事のURLから全文を取得"""
    try:
        print(f"Fetching full content from: {article_url}")
        response = requests.get(article_url, timeout=30)
        response.raise_for_status()
        
        soup = BeautifulSoup(response.content, 'html.parser')
        
        # AWSブログの記事本文を抽出
        article_content = soup.find('div', class_='blog-post-content')
        if not article_content:
            # 代替セレクタを試行
            article_content = soup.find('div', {'id': 'main-col-body'})
        if not article_content:
            article_content = soup.find('article')
        
        if article_content:
            # テキストのみを抽出し、不要な空白を削除
            text = article_content.get_text(separator='\n', strip=True)
            # 連続する空行を削除
            text = re.sub(r'\n\s*\n', '\n\n', text)
            return text
        else:
            print("Could not find article content in HTML")
            return None
            
    except Exception as e:
        print(f"Error fetching article content: {str(e)}")
        return None

def generate_summaries(article):
    # 記事の全文を取得
    content = get_full_article_content(article.link)
    print(f"Using full article content, length: {len(content)}")
    
    summaries = {}
    for audience in ["初心者", "中級者"]:
        print(f"Processing {audience} summary...")
        summaries[audience] = call_agentcore_agent(content, audience)
    return summaries

def format_summary_content(summary_text):
    """要約テキストをトピック別のHTMLに変換"""
    # MarkdownをHTMLに変換
    import html
    
    # エスケープ処理
    summary_text = html.escape(summary_text)
    
    # 「はじめに」セクションや導入文を削除
    lines = summary_text.split('\n')
    filtered_lines = []
    skip_until_topic = False
    found_first_topic = False
    
    for line in lines:
        line_stripped = line.strip()
        
        # 最初の###トピックが見つかるまではスキップ
        if line_stripped.startswith('###'):
            found_first_topic = True
            skip_until_topic = False
        
        # 「はじめに」や導入文を含む行をスキップ
        if not found_first_topic and (
            'はじめに' in line_stripped or 
            '主要トピック' in line_stripped or
            'この記事では' in line_stripped or
            '以下では' in line_stripped or
            line_stripped.endswith('です。') or
            line_stripped.endswith('しましょう。')
        ):
            continue
            
        # 最初のトピックが見つかったら、それ以降はすべて含める
        if found_first_topic or line_stripped.startswith('###'):
            filtered_lines.append(line)
    
    summary_text = '\n'.join(filtered_lines)
    
    # Markdown変換
    # ### を h2 に（大きくして線を追加）
    summary_text = re.sub(r'^### (.+)$', r'<h2 class="topic-title">\1</h2>', summary_text, flags=re.MULTILINE)
    summary_text = re.sub(r'^## (.+)$', r'<h3>\1</h3>', summary_text, flags=re.MULTILINE)
    summary_text = re.sub(r'^# (.+)$', r'<h3>\1</h3>', summary_text, flags=re.MULTILINE)
    
    # タイトルから「中級者」を削除
    summary_text = re.sub(r'中級者向け', '', summary_text)
    summary_text = re.sub(r'中級者', '', summary_text)
    
    # **太字** を <strong> に
    summary_text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', summary_text)
    
    # リスト（- と ・）を <ul><li> に
    lines = summary_text.split('\n')
    html_lines = []
    in_list = False
    
    for line in lines:
        line = line.strip()
        if line.startswith('- ') or line.startswith('・'):
            if not in_list:
                html_lines.append('<ul>')
                in_list = True
            # リスト記号を削除してli要素に
            if line.startswith('- '):
                content = line[2:]
            else:  # ・で始まる場合
                content = line[1:]
            html_lines.append(f'<li>{content}</li>')
        else:
            if in_list:
                html_lines.append('</ul>')
                in_list = False
            if line:
                html_lines.append(f'<p>{line}</p>')
            else:
                html_lines.append('<br>')
    
    if in_list:
        html_lines.append('</ul>')
    
    return '\n'.join(html_lines)

def is_article_processed(article_id):
    dynamodb = boto3.resource('dynamodb')
    table = dynamodb.Table(os.environ['TABLE_NAME'])
    
    try:
        response = table.get_item(Key={'article_id': article_id})
        return 'Item' in response
    except:
        return False

def mark_article_processed(article_id):
    dynamodb = boto3.resource('dynamodb')
    table = dynamodb.Table(os.environ['TABLE_NAME'])
    table.put_item(Item={'article_id': article_id})

def create_article_page(article, summaries):
    article_date = datetime(*article.published_parsed[:6]).strftime('%Y-%m-%d')
    # ファイル名をタイトルベースに変更
    safe_title = re.sub(r'[^\w\s-]', '', article.title).strip()[:50]
    safe_title = re.sub(r'[-\s]+', '-', safe_title)
    html_content = f"""
<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{article.title}</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; line-height: 1.6; color: #333; background: #fafafa; }}
        .container {{ max-width: 800px; margin: 0 auto; padding: 40px 20px; }}
        .header {{ text-align: center; margin-bottom: 60px; }}
        .header h1 {{ font-size: 24px; font-weight: 600; color: #1a1a1a; margin-bottom: 8px; }}
        .header p {{ color: #666; font-size: 14px; }}
        .article {{ background: white; border-radius: 8px; padding: 40px; margin-bottom: 40px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
        .article-title {{ font-size: 20px; font-weight: 600; color: #1a1a1a; margin-bottom: 8px; }}
        .article-date {{ color: #666; font-size: 14px; margin-bottom: 32px; }}
        .tabs {{ display: flex; border-bottom: 1px solid #e5e5e5; margin-bottom: 32px; }}
        .tab {{ padding: 12px 24px; border: none; background: none; cursor: pointer; font-size: 14px; color: #666; border-bottom: 2px solid transparent; transition: all 0.2s; }}
        .tab.active {{ color: #007aff; border-bottom-color: #007aff; }}
        .tab:hover {{ color: #007aff; }}
        .summary {{ display: none; }}
        .summary.active {{ display: block; }}
        .topic {{ margin-bottom: 32px; padding-bottom: 24px; border-bottom: 1px solid #f0f0f0; }}
        .topic:last-child {{ border-bottom: none; margin-bottom: 0; }}
        .topic h3 {{ font-size: 16px; font-weight: 600; color: #1a1a1a; margin-bottom: 16px; }}
        .topic-title {{ font-size: 18px; font-weight: 600; color: #1a1a1a; margin-bottom: 16px; padding-bottom: 8px; border-bottom: 1px solid #e5e5e5; }}
        .topic p {{ color: #333; margin-bottom: 12px; }}
        .actions {{ display: flex; gap: 16px; justify-content: center; margin-top: 40px; }}
        .btn {{ padding: 12px 24px; border: 1px solid #e5e5e5; border-radius: 6px; text-decoration: none; font-size: 14px; transition: all 0.2s; }}
        .btn-primary {{ background: #007aff; color: white; border-color: #007aff; }}
        .btn-primary:hover {{ background: #0056b3; }}
        .btn-secondary {{ background: white; color: #333; }}
        .btn-secondary:hover {{ background: #f5f5f5; }}
        @media (max-width: 768px) {{
            .container {{ padding: 20px 16px; }}
            .article {{ padding: 24px; }}
            .tabs {{ flex-direction: column; }}
            .tab {{ text-align: left; }}
            .actions {{ flex-direction: column; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>週刊AWS解説</h1>
            <p>AWSの最新情報をレベル別に解説</p>
        </div>
        
        <div class="article">
            <h2 class="article-title">{article.title}</h2>
            <p class="article-date">{article_date}</p>
            
            <div class="tabs">
                <button class="tab active" onclick="showSummary('初心者')">初心者</button>
                <button class="tab" onclick="showSummary('中級者')">中級者</button>
            </div>
            
            <div id="初心者" class="summary active">
                {format_summary_content(summaries['初心者'])}
            </div>
            <div id="中級者" class="summary">
                {format_summary_content(summaries['中級者'])}
            </div>
        </div>
        
        <div class="actions">
            <a href="{article.link}" target="_blank" class="btn btn-primary">AWS公式ブログを読む</a>
            <a href="../index.html" class="btn btn-secondary">ホームに戻る</a>
        </div>
    </div>
    
    <script>
        function showSummary(level) {{
            document.querySelectorAll('.tab').forEach(tab => tab.classList.remove('active'));
            document.querySelectorAll('.summary').forEach(summary => summary.classList.remove('active'));
            
            event.target.classList.add('active');
            document.getElementById(level).classList.add('active');
        }}
    </script>
</body>
</html>
    """
    
    s3 = boto3.client('s3')
    file_name = f"articles/{article_date}-{safe_title}.html"
    s3.put_object(
        Bucket=os.environ['S3_BUCKET'],
        Key=file_name,
        Body=html_content,
        ContentType='text/html'
    )

def update_index_page(articles):
    index_html = f"""
<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>週刊AWS解説</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; line-height: 1.6; color: #333; background: #fafafa; }}
        .container {{ max-width: 800px; margin: 0 auto; padding: 40px 20px; }}
        .header {{ text-align: center; margin-bottom: 60px; }}
        .header h1 {{ font-size: 32px; font-weight: 700; color: #1a1a1a; margin-bottom: 16px; }}
        .header p {{ color: #666; font-size: 16px; }}
        .articles {{ display: flex; flex-direction: column; gap: 16px; }}
        .article-card {{ background: white; border-radius: 8px; padding: 24px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); transition: all 0.2s; }}
        .article-card:hover {{ transform: translateY(-2px); box-shadow: 0 4px 12px rgba(0,0,0,0.15); }}
        .article-title {{ font-size: 18px; font-weight: 600; color: #1a1a1a; margin-bottom: 8px; }}
        .article-date {{ color: #666; font-size: 14px; margin-bottom: 16px; }}
        .article-link {{ color: #007aff; text-decoration: none; font-weight: 500; }}
        .article-link:hover {{ text-decoration: underline; }}
        @media (max-width: 768px) {{
            .container {{ padding: 20px 16px; }}
            .header h1 {{ font-size: 24px; }}
            .article-card {{ padding: 20px; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>週刊AWS解説</h1>
            <p>AWSの最新情報をレベル別に解説</p>
        </div>
        
        <div class="articles">
            {generate_article_cards(articles)}
        </div>
    </div>
</body>
</html>
    """
    
    s3 = boto3.client('s3')
    s3.put_object(
        Bucket=os.environ['S3_BUCKET'],
        Key='index.html',
        Body=index_html,
        ContentType='text/html'
    )

def generate_article_cards(articles):
    cards = []
    for article in articles:
        article_date = datetime(*article.published_parsed[:6]).strftime('%Y-%m-%d')
        article_id = hashlib.md5(f"{article.title}_{article_date}".encode()).hexdigest()
        safe_filename = re.sub(r'[^\w\s-]', '', article.title).strip()[:50]
        safe_filename = re.sub(r'[-\s]+', '-', safe_filename)
        
        # 処理済みの記事のみリンクを有効に
        if is_article_processed(article_id):
            link = f'<a href="articles/{article_date}-{safe_filename}.html" class="article-link">記事を読む →</a>'
        else:
            link = '<span class="article-link" style="color: #999;">処理中...</span>'
            
        card = f"""
            <div class="article-card">
                <h3 class="article-title">{article.title}</h3>
                <p class="article-date">{article_date}</p>
                {link}
            </div>
        """
        cards.append(card)
    return ''.join(cards)

def invalidate_cloudfront_cache():
    """CloudFrontキャッシュを削除"""
    try:
        cloudfront = boto3.client('cloudfront')
        distribution_id = os.environ.get('CLOUDFRONT_DISTRIBUTION_ID')
        
        if distribution_id:
            cloudfront.create_invalidation(
                DistributionId=distribution_id,
                InvalidationBatch={
                    'Paths': {
                        'Quantity': 1,
                        'Items': ['/*']
                    },
                    'CallerReference': str(uuid.uuid4())
                }
            )
            print(f"CloudFront cache invalidation created for distribution: {distribution_id}")
        else:
            print("CLOUDFRONT_DISTRIBUTION_ID not set, skipping cache invalidation")
    except Exception as e:
        print(f"Error invalidating CloudFront cache: {str(e)}")

def send_sns_notification(processed_count, total_count):
    """SNSで処理結果を通知"""
    try:
        sns = boto3.client('sns')
        topic_arn = os.environ.get('SNS_TOPIC_ARN')
        
        if topic_arn:
            message = f"週刊AWS要約処理が完了しました。\n\n処理済み記事数: {processed_count}\n新規記事数: {total_count}\n\n処理時刻: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            
            sns.publish(
                TopicArn=topic_arn,
                Subject="週刊AWS要約処理完了通知",
                Message=message
            )
            print(f"SNS notification sent to topic: {topic_arn}")
        else:
            print("SNS_TOPIC_ARN not set, skipping notification")
    except Exception as e:
        print(f"Error sending SNS notification: {str(e)}")
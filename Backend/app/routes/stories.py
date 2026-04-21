# Standard library imports
import os
from datetime import datetime
import json
import uuid
import math

# Third-party imports
from flask import Blueprint, jsonify, request, send_file, Response
import psycopg2.extras
import lancedb
from dateutil import parser

# Local application imports
from app.config import Config
from app.models.db_service import get_db_service
from app.LLM.impact_analyzer import analyze_test_case_impacts
from app.utils.excel_util import generate_excel
from app.LLM.Test_case_generator import Chat_RAG
stories_bp = Blueprint('stories', __name__)


def _resolve_data_path(raw_path: str, fallback: str) -> str:
    value = (raw_path or fallback).strip()
    normalized = os.path.normpath(value)
    if os.path.isabs(normalized):
        return normalized

    backend_dir = Config.BASE_DIR
    project_root = os.path.dirname(backend_dir)
    if normalized.startswith("Backend" + os.sep):
        return os.path.normpath(os.path.join(project_root, normalized))
    return os.path.normpath(os.path.join(backend_dir, normalized))

def serialize_datetime(obj):
    """Helper function to serialize datetime objects"""
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)

@stories_bp.route('/', methods=['GET'])
def get_stories():
    """Get all stories with pagination and sorting"""
    try:
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        sort_order = request.args.get('sort_order', 'desc')
        project_id = request.args.get('project_id')

        print("DEBUG: Fetching stories with params:", {
            'page': page,
            'per_page': per_page,
            'sort_order': sort_order,
            'project_id': project_id
        })
            
        # Validate sort_order
        if sort_order not in ['asc', 'desc', 'random']:
            return jsonify({'error': 'Invalid sort_order. Must be "asc", "desc", or "random"'}), 400

        # Get stories from PostgreSQL
        query = """
            SELECT 
                story_id as id,
                story_description as description,
                project_id,
                test_case_json,
                test_case_generated,
                created_on as test_case_created_time,
                source,
                impacted_test_cases_count as "impactedTestCases",  -- Use double quotes to preserve case
                COALESCE(jsonb_array_length(test_case_json->'test_cases'), 0) as test_case_count,
                inputs->>'content' as document_content,
                inputs->>'file_content' as file_content
            FROM test_cases
            WHERE test_case_generated = TRUE
        """
        params = []

        # Add project filter if specified
        if project_id:
            query += " AND project_id = %s"
            params.append(project_id)

        # Add sorting
        if sort_order == 'random':
            query += " ORDER BY RANDOM()"
        else:
            query += f" ORDER BY created_on {sort_order}"

        # Add pagination
        query += " LIMIT %s OFFSET %s"
        params.extend([per_page, (page - 1) * per_page])

        
        # Get embedding timestamps and doc_content_text from LanceDB
        try:
            db = lancedb.connect(Config.LANCE_DB_PATH)
            
            # Check if table exists
            available_tables = db.table_names()
            print(f"Available LanceDB tables: {available_tables}")
            
            if Config.TABLE_NAME_LANCE in available_tables:
                table = db.open_table(Config.TABLE_NAME_LANCE)
                lance_data = table.to_pandas()
                embedding_timestamps = dict(zip(lance_data['storyID'], lance_data['embedding_timestamp']))
                doc_content_texts = dict(zip(lance_data['storyID'], lance_data['doc_content_text']))
            else:
                print(f"Table {Config.TABLE_NAME_LANCE} not found. Available tables: {available_tables}")
                # Create empty mappings if table doesn't exist
                embedding_timestamps = {}
                doc_content_texts = {}
        except Exception as e:
            print(f"Error connecting to LanceDB: {e}")
            # Create empty mappings if LanceDB connection fails
            embedding_timestamps = {}
            doc_content_texts = {}
        
        # Execute query
        with Config.get_postgres_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                cursor.execute(query, params)
                stories = cursor.fetchall()
                
                # Get total count for pagination
                count_query = """
                    SELECT COUNT(*) 
                    FROM test_cases 
                    WHERE test_case_generated = TRUE
                """
                count_params = []
                if project_id:
                    count_query += " AND project_id = %s"
                    count_params.append(project_id)

                cursor.execute(count_query, count_params)
                total = cursor.fetchone()[0]

                # Process results
                result = {
                    'stories': [],
                    'pagination': {
                        'total': total,
                        'page': page,
                        'per_page': per_page,
                        'total_pages': math.ceil(total / per_page)
                    }
                }

                # Format each story
                for story in stories:
                    story_dict = dict(story)
                    
                    # Add download link
                    story_dict['download_link'] = f"/api/stories/download/{story_dict['id']}"
                    
                    # Parse source info
                    source = story_dict.get('source', 'backend')
                    if isinstance(source, str):
                        try:
                            source = json.loads(source)
                        except:
                            source = {'story': source, 'test_cases': source}
                    story_dict['source'] = source

                    # Add embedding timestamp from LanceDB
                    story_dict['embedding_timestamp'] = embedding_timestamps.get(story_dict['id'])
                    if story_dict['embedding_timestamp'] and hasattr(story_dict['embedding_timestamp'], 'isoformat'):
                        story_dict['embedding_timestamp'] = story_dict['embedding_timestamp'].isoformat()

                    # Format test case creation time
                    if story_dict.get('test_case_created_time'):
                        story_dict['test_case_created_time'] = story_dict['test_case_created_time'].isoformat()

                    # Get document content from LanceDB's doc_content_text
                    story_dict['doc_content_text'] = doc_content_texts.get(story_dict['id'])

                    # Ensure impactedTestCases is included with the correct case
                    if 'impactedtestcases' in story_dict:
                        story_dict['impactedTestCases'] = story_dict.pop('impactedtestcases')
                    elif 'impactedTestCases' not in story_dict:
                        story_dict['impactedTestCases'] = story_dict.get('impactedTestCases', 0)


                    result['stories'].append(story_dict)

                return jsonify(result), 200

    except Exception as e:
        print(f"❌ Error fetching stories: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/<story_id>', methods=['GET'])
def get_story(story_id):
    """Get a specific story"""
    try:
        if not story_id:
            return jsonify({'error': 'Story ID is required'}), 400

        db_service = get_db_service()
        story = db_service.get_story(story_id)

        if story:
            if story.get('document_content') is None:
                try:
                    with psycopg2.connect(**db_service.postgres_config) as conn:
                        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                            cur.execute("""
                                SELECT inputs
                                FROM test_cases
                                WHERE story_id = %s
                                ORDER BY created_on DESC NULLS LAST
                                LIMIT 1
                            """, (story_id,))
                            row = cur.fetchone()
                            if row and row['inputs']:
                                inputs = row['inputs']
                                if isinstance(inputs, str):
                                    inputs = json.loads(inputs)
                                story['document_content'] = inputs.get('content') or inputs.get('file_content')
                except Exception as e:
                    print(f"Error loading document content from PostgreSQL for {story_id}: {str(e)}")
            return jsonify(story)

        # Fallback to PostgreSQL if LanceDB does not have the story
        try:
            with psycopg2.connect(**db_service.postgres_config) as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                    cur.execute("""
                        SELECT story_description, project_id, inputs, created_on
                        FROM test_cases
                        WHERE story_id = %s
                        ORDER BY created_on DESC NULLS LAST
                        LIMIT 1
                    """, (story_id,))
                    row = cur.fetchone()

                    if row:
                        inputs = row['inputs'] if row['inputs'] else {}
                        if isinstance(inputs, str):
                            inputs = json.loads(inputs)

                        document_content = inputs.get('content') or inputs.get('file_content')
                        return jsonify({
                            'id': story_id,
                            'description': row['story_description'],
                            'document_content': document_content,
                            'test_case_count': 0,
                            'download_link': f'/api/stories/download/{story_id}',
                            'test_case_created_time': row['created_on'].isoformat() if row['created_on'] else None,
                            'embedding_timestamp': None,
                            'project_id': row['project_id'] or '',
                            'source': {
                                'story': 'postgres',
                                'test_cases': 'postgres'
                            }
                        })
        except Exception as e:
            print(f"Error getting story {story_id} from PostgreSQL: {str(e)}")

        return jsonify({'error': f'Story not found: {story_id}'}), 404
    except Exception as e:
        print(f"Error getting story {story_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@stories_bp.route('/<story_id>', methods=['DELETE'])
def delete_story(story_id):
    """Delete a story and its related generated artifacts from PostgreSQL and LanceDB."""
    try:
        if not story_id:
            return jsonify({'error': 'Story ID is required'}), 400

        deleted_impacts = 0
        deleted_test_cases = 0
        lance_deleted = 0

        # Remove relational data first.
        with Config.get_postgres_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    DELETE FROM test_case_impacts
                    WHERE new_story_id = %s OR original_story_id = %s
                    """,
                    (story_id, story_id),
                )
                deleted_impacts = cursor.rowcount or 0

                cursor.execute(
                    """
                    DELETE FROM test_cases
                    WHERE story_id = %s
                    """,
                    (story_id,),
                )
                deleted_test_cases = cursor.rowcount or 0

                conn.commit()

        # Remove vector record so scheduler does not regenerate it.
        try:
            db = lancedb.connect(Config.LANCE_DB_PATH)
            if Config.TABLE_NAME_LANCE in db.table_names():
                table = db.open_table(Config.TABLE_NAME_LANCE)
                lance_df = table.to_pandas()
                matching_rows = lance_df[lance_df['storyID'] == story_id]
                lance_deleted = len(matching_rows)
                if lance_deleted > 0:
                    safe_story_id = story_id.replace("\\", "\\\\").replace("'", "\\'")
                    table.delete(f"storyID = '{safe_story_id}'")
        except Exception as lance_error:
            print(f"Warning: failed deleting story {story_id} from LanceDB: {lance_error}")

        if deleted_test_cases == 0 and lance_deleted == 0:
            return jsonify({'error': f'Story not found: {story_id}'}), 404

        return jsonify({
            'message': 'Story deleted successfully',
            'story_id': story_id,
            'deleted_test_cases': deleted_test_cases,
            'deleted_impacts': deleted_impacts,
            'deleted_lance_rows': lance_deleted,
        }), 200
    except Exception as e:
        print(f"Error deleting story {story_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/search', methods=['POST'])
def search_stories():
    """Search for similar stories"""
    try:
        data = request.get_json()
        if not data or 'query' not in data:
            return jsonify({'error': 'Query is required'}), 400
            
        query = data['query']
        limit = data.get('limit', 5)
        
        if not query.strip():
            return jsonify({'error': 'Query cannot be empty'}), 400
            
        if limit < 1:
            limit = 5
            
        db_service = get_db_service()
        results = db_service.search_similar_stories(query, limit)
        return jsonify(results)
    except Exception as e:
        print(f"Error searching stories: {str(e)}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/testcases/download/<story_id>', methods=['GET'])
def download_test_cases(story_id):
    """Download test cases for a story as Excel file"""
    try:
        db_service = get_db_service()
        
        # Get story details from LanceDB
        story = db_service.get_story(story_id)
        if not story:
            return jsonify({
                'error': f'Story not found with ID: {story_id}'
            }), 404

        # Get test cases from PostgreSQL
        with psycopg2.connect(**db_service.postgres_config) as conn:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT test_case_json, story_description 
                    FROM test_cases 
                    WHERE story_id = %s
                """, (story_id,))
                result = cursor.fetchone()

                if not result:
                    return jsonify({
                        'error': f'No test cases found for story ID: {story_id}'
                    }), 404

                # Parse the test cases JSON if it's a string
                test_case_json = result[0]
                if isinstance(test_case_json, str):
                    try:
                        test_case_json = json.loads(test_case_json)
                    except json.JSONDecodeError as e:
                        print(f"Error parsing test cases JSON: {str(e)}")
                        return jsonify({
                            'error': 'Invalid test cases data format'
                        }), 500

                # Prepare data for Excel generation
                test_case_json = {
                    'storyID': story_id,
                    'storyDescription': result[1],
                    'testcases': test_case_json['test_cases']
                }
                print(test_case_json)

                # Generate Excel file
                try:
                    excel_file = generate_excel(test_case_json)
                    return send_file(
                        excel_file,
                        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                        as_attachment=True,
                        download_name=f'test_cases_{story_id}.xlsx'
                    )
                except Exception as e:
                    print(f"Error generating Excel file: {str(e)}")
                    return jsonify({
                        'error': 'Failed to generate Excel file',
                        'details': str(e)
                    }), 500

    except Exception as e:
        print(f"Error in download_test_cases: {str(e)}")
        return jsonify({
            'error': 'Failed to download test cases',
            'details': str(e)
        }), 500

@stories_bp.route('/<story_id>/testcases', methods=['GET'])
def get_story_testcases(story_id):
    """Get test cases for a specific story"""
    try:
        print(f"Fetching test cases for story: {story_id}")
        db_service = get_db_service()
        
        # Get test cases from PostgreSQL
        with psycopg2.connect(**db_service.postgres_config) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT test_case_json, story_description, project_id
                    FROM test_cases
                    WHERE story_id = %s
                """, (story_id,))
                result = cur.fetchone()

                if result and result[0]:
                    print("Raw database result:", result)
                    # Parse the test cases JSON if it's a string
                    test_case_json = result[0]
                    if isinstance(test_case_json, str):
                        try:
                            test_case_json = json.loads(test_case_json)
                            print("Parsed JSON from string:", test_case_json)
                        except json.JSONDecodeError as e:
                            print(f"Error parsing test cases JSON: {str(e)}")
                            return jsonify({
                                'error': 'Invalid test cases data format'
                            }), 500

                    print("Raw test case JSON:", test_case_json)

                    # Prepare data in the same format as the download endpoint
                    response_data = {
                        'storyID': story_id,
                        'storyDescription': result[1],
                        'project_id': result[2],
                        'testcases': test_case_json.get('test_cases', [])
                    }

                    print("Processed response data:", response_data)
                    print("Number of test cases:", len(response_data['testcases']))

                    return jsonify(response_data)
                
                print(f"No test cases found for story {story_id}")
                return jsonify({
                    'storyID': story_id,
                    'storyDescription': None,
                    'project_id': None,
                    'testcases': []
                })

    except Exception as e:
        print(f"Error getting test cases for story {story_id}: {str(e)}")
        return jsonify({'error': 'Internal server error'}), 500

@stories_bp.route('/next-reload', methods=['GET'])
def get_next_reload():
    try:
        # Use dynamic path instead of hardcoded path
        import os
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        next_reload_file = os.path.join(base_dir, 'next_reload.txt')
        
        if os.path.exists(next_reload_file):
            with open(next_reload_file, 'r') as f:
                content = f.read().strip()
                return content, 200
        else:
            # If file doesn't exist, return current time + 5 minutes
            from datetime import datetime, timedelta
            next_time = datetime.now() + timedelta(minutes=5)
            return next_time.isoformat(), 200
    except Exception as e:
        print(f"Error reading next reload time: {str(e)}")
        # Return current time + 5 minutes as fallback
        from datetime import datetime, timedelta
        next_time = datetime.now() + timedelta(minutes=5)
        return next_time.isoformat(), 200

@stories_bp.route('/trigger-reload', methods=['POST'])
def trigger_reload():
    """Trigger the scheduler to run immediately"""
    try:
        from scheduler import scheduled_job
        scheduled_job()
        return jsonify({'message': 'Scheduler triggered successfully'}), 200
    except Exception as e:
        print(f"Error triggering scheduler: {str(e)}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/rag-chat', methods=['POST'])
def rag_chat():
    """RAG chatbot endpoint: retrieves similar test cases, sends them as context to Gemini, returns generated test cases."""
    try:
        data = request.get_json()
        if not data or 'query' not in data:
            return jsonify({'error': 'Query is required'}), 400
        user_query = data['query']
        # 1. Retrieve similar stories and their test cases
        rag_results = Chat_RAG(user_query, top_k=3)
        context_cases = []
        for res in rag_results:
            tc_json = res.get('test_case_json')
            if tc_json and isinstance(tc_json, dict) and 'test_cases' in tc_json:
                context_cases.extend(tc_json['test_cases'])
        if not context_cases:
            return jsonify({'error': 'No relevant test cases found.'}), 404

        # 2. Build prompt for Gemini
        context_str = '\n'.join([
            f"Test Case {i+1}: {tc.get('title', '')}\nDescription: {tc.get('description', '')}\nSteps: {tc.get('steps', [])}\nExpected Result: {tc.get('expected_result', '')}\n" for i, tc in enumerate(context_cases)
        ])
        prompt = f"""
You are an experienced QA analyst. Here are test cases from similar stories:
{context_str}

Now, based on the following user story, generate new, comprehensive test cases in JSON format (fields: id, title, steps, expected_result, priority):
{user_query}
"""

        # 3. Call Gemini LLM using the configured object
        response = Config.llm.invoke(prompt)
        text = response.content.strip()
        print("LLM raw output:", repr(text))
        # Clean triple backticks and ```json
        cleaned = text.strip()
        if cleaned.startswith('```json'):
            cleaned = cleaned[7:]
        if cleaned.startswith('```'):
            cleaned = cleaned[3:]
        if cleaned.endswith('```'):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
        import json
        try:
            parsed = json.loads(cleaned)
            # If it's a list of test cases, return as JSON
            if isinstance(parsed, list):
                return jsonify({'testCases': parsed})
            # If it's a dict with 'test_cases', return that
            if isinstance(parsed, dict) and 'test_cases' in parsed:
                return jsonify({'testCases': parsed['test_cases']})
            # Otherwise, return the parsed object
            return jsonify({'testCases': parsed})
        except Exception as e:
            print("Failed to parse LLM output as JSON:", e)
            return jsonify({'raw': cleaned, 'error': 'Failed to parse LLM output as JSON'}), 200
    except Exception as e:
        print(f"Error in rag_chat: {str(e)}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/projects', methods=['GET'])
def get_projects():
    """Get unique project IDs"""
    try:
        db_service = get_db_service()
        
        # Get stories from LanceDB
        stories_table = db_service.lance_db.open_table(Config.TABLE_NAME_LANCE)
        lance_stories = stories_table.to_pandas()
        
        # Get unique project IDs
        project_ids = lance_stories['project_id'].dropna().unique().tolist()
        project_ids = [pid for pid in project_ids if pid and pid.strip()]
        
        return jsonify({
            'projects': project_ids
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/upload', methods=['POST'])
def upload_story():
    """Queue a story file/content under uploaded_docs for standalone scheduler processing."""
    try:
        import os
        import urllib.request
        import urllib.error

        project_id = request.form.get('project_id')
        story_id = request.form.get('story_id')
        content = request.form.get('content')
        file = request.files.get('file')
        source = request.form.get('source', 'backend')

        if not project_id or not story_id or (not content and not file):
            return jsonify({'error': 'Project ID, Story ID, and either Content or File are required'}), 400

        db_service = get_db_service()
        existing_story = db_service.get_story(story_id)
        if existing_story:
            return jsonify({'error': f'Story with ID "{story_id}" already exists'}), 409

        upload_dir = _resolve_data_path(os.getenv("UPLOAD_FOLDER"), "data/uploaded_docs")
        project_dir = os.path.join(upload_dir, project_id)
        os.makedirs(project_dir, exist_ok=True)

        queued_file_name = None
        queued_file_path = None
        created_from_text = False

        if file and file.filename:
            allowed_extensions = {'.pdf', '.docx', '.txt'}
            file_ext = os.path.splitext(file.filename)[1].lower()
            if file_ext not in allowed_extensions:
                return jsonify({
                    'error': f'File type {file_ext} not supported. Allowed: {", ".join(sorted(allowed_extensions))}'
                }), 400

            queued_file_name = f"{story_id}{file_ext}"
            queued_file_path = os.path.join(project_dir, queued_file_name)

            if os.path.exists(queued_file_path):
                return jsonify({'error': f'Queued file already exists for story "{story_id}"'}), 409

            file.save(queued_file_path)
        else:
            queued_file_name = f"{story_id}.txt"
            queued_file_path = os.path.join(project_dir, queued_file_name)

            if os.path.exists(queued_file_path):
                return jsonify({'error': f'Queued file already exists for story "{story_id}"'}), 409

            with open(queued_file_path, 'w', encoding='utf-8') as handle:
                handle.write(content or "")
            created_from_text = True

        scheduler_triggered = False
        try:
            req = urllib.request.Request(
                'http://127.0.0.1:5001/api/scheduler/trigger',
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=3):
                scheduler_triggered = True
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError):
            scheduler_triggered = False

        return jsonify({
            'message': 'Story queued for scheduler processing',
            'story_id': story_id,
            'project_id': project_id,
            'queued': True,
            'scheduler_triggered': scheduler_triggered,
            'queued_file': queued_file_name,
            'created_from_text': created_from_text,
            'source': source,
            'test_cases_generated': False,
            'impact_analysis_pending': True
        }), 202

    except Exception as e:
        print(f"Error in upload_story: {str(e)}")
        return jsonify({'error': f'Internal server error: {str(e)}'}), 500

@stories_bp.route('/impacts/<project_id>', methods=['GET'])
def get_project_impacts(project_id):
    """Get all impact analyses for a project"""
    try:
        db_service = get_db_service()
        # Use Config's connection method with context managers
        with Config.get_postgres_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                cursor.execute("""
                    SELECT 
                        tci.impact_id,
                        tci.new_story_id,
                        tci.original_story_id,
                        tci.original_test_case_id,
                        tci.modified_test_case_id,
                        tci.impact_created_on,
                        tci.similarity_score,
                        tci.impact_analysis_json,
                        tc.story_description as original_story_description
                    FROM test_case_impacts tci
                    JOIN test_cases tc ON tc.story_id = tci.original_story_id
                    WHERE tci.project_id = %s
                    ORDER BY tci.impact_created_on DESC
                """, (project_id,))
                
                impacts = cursor.fetchall()
                
                return jsonify({
                    'project_id': project_id,
                    'total_impacts': len(impacts),
                    'impacts': [dict(impact) for impact in impacts]
                }), 200
                
    except Exception as e:
        print(f"❌ Error fetching project impacts: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/impacts/story/<story_id>', methods=['GET'])
def get_story_impacts(story_id):
    """Get impacts where this story is either the source or target"""
    try:
        db_service = get_db_service()
        # Use Config's connection method with context managers
        with Config.get_postgres_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                cursor.execute("""
                    SELECT 
                        tci.*,
                        tc_orig.story_description as impacted_story_description,
                        tc_new.story_description as new_story_description
                    FROM test_case_impacts tci
                    JOIN test_cases tc_orig ON tc_orig.story_id = tci.original_story_id
                    JOIN test_cases tc_new ON tc_new.story_id = tci.new_story_id
                    WHERE tci.original_story_id = %s OR tci.new_story_id = %s
                    ORDER BY tci.impact_created_on DESC
                """, (story_id, story_id))
                
                impacts = cursor.fetchall()
                
                # Organize impacts by role (source vs target)
                caused_impacts = []
                received_impacts = []
                
                for impact in impacts:
                    impact_dict = dict(impact)
                    if impact['new_story_id'] == story_id:
                        caused_impacts.append(impact_dict)
                    else:
                        received_impacts.append(impact_dict)
                
                return jsonify({
                    'story_id': story_id,
                    'total_impacts': len(impacts),
                    'caused_impacts': caused_impacts,
                    'received_impacts': received_impacts
                }), 200
                
    except Exception as e:
        print(f"❌ Error fetching story impacts: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/impacts/details/<impact_id>', methods=['GET'])
def get_impact_details(impact_id):
    """Get detailed view of a specific impact"""
    try:
        db_service = get_db_service()
        # Use Config's connection method with context managers
        with Config.get_postgres_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                cursor.execute("""
                    SELECT 
                        tci.*,
                        tc_orig.story_description as original_story_description,
                        tc_orig.test_case_json as original_test_cases,
                        tc_new.story_description as new_story_description,
                        tc_new.test_case_json as new_test_cases
                    FROM test_case_impacts tci
                    JOIN test_cases tc_orig ON tc_orig.story_id = tci.original_story_id
                    JOIN test_cases tc_new ON tc_new.story_id = tci.new_story_id
                    WHERE tci.impact_id = %s
                """, (impact_id,))
                
                impact = cursor.fetchone()
                
                if not impact:
                    return jsonify({'error': 'Impact not found'}), 404
                    
                return jsonify(dict(impact)), 200
                
    except Exception as e:
        print(f"❌ Error fetching impact details: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/impacts/summary/<project_id>', methods=['GET'])
def get_project_impact_summary(project_id):
    """Get summary of impacts in a project"""
    try:
        db_service = get_db_service()
        cursor = db_service.conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        
        # Get summary from our view
        cursor.execute("""
            SELECT * FROM test_case_impact_summary
            WHERE project_id = %s
            ORDER BY total_impacts DESC
        """, (project_id,))
        
        summaries = cursor.fetchall()
        cursor.close()
        
        return jsonify({
            'project_id': project_id,
            'total_stories': len(summaries),
            'stories_with_impacts': len([s for s in summaries if s['total_impacts'] > 0]),
            'summaries': [dict(summary) for summary in summaries]
        }), 200
        
    except Exception as e:
        print(f"❌ Error fetching impact summary: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/impacts/analyze', methods=['POST'])
async def trigger_impact_analysis():
    """Manually trigger impact analysis for a story"""
    try:
        data = request.get_json()
        story_id = data.get('story_id')
        project_id = data.get('project_id')
        
        if not story_id or not project_id:
            return jsonify({
                'error': 'Both story_id and project_id are required'
            }), 400
            
        # Run impact analysis
        await analyze_test_case_impacts(story_id, project_id)
        
        return jsonify({
            'message': 'Impact analysis triggered successfully',
            'story_id': story_id,
            'project_id': project_id
        }), 200
        
    except Exception as e:
        print(f"❌ Error triggering impact analysis: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/<story_id>/test-cases/<test_case_id>', methods=['GET'])
def get_test_case(story_id, test_case_id):
    """Get a specific test case from a story"""
    try:
        print(f"Fetching test case {test_case_id} from story {story_id}")
        db_service = get_db_service()
        
        # Get test cases from PostgreSQL
        with psycopg2.connect(**db_service.postgres_config) as conn:
            with conn.cursor() as cur:
                # Use a JSON path query to extract the specific test case
                cur.execute("""
                    WITH test_cases_array AS (
                        SELECT jsonb_array_elements(test_case_json->'test_cases') as test_case
                        FROM test_cases
                        WHERE story_id = %s
                    )
                    SELECT test_case
                    FROM test_cases_array
                    WHERE test_case->>'id' = %s
                    OR test_case->>'test_case_id' = %s
                    LIMIT 1
                """, (story_id, test_case_id, test_case_id))
                result = cur.fetchone()

                if not result:
                    return jsonify({
                        'error': f'Test case {test_case_id} not found in story {story_id}'
                    }), 404

                test_case = result[0]
                return jsonify({
                    'id': test_case.get('id') or test_case.get('test_case_id'),
                    'title': test_case.get('title'),
                    'test_steps': test_case.get('steps', []),
                    'expected_result': test_case.get('expected_result', ''),
                    'priority': test_case.get('priority', 'medium'),
                    'severity': test_case.get('severity', 'medium')
                })

    except Exception as e:
        print(f"Error getting test case {test_case_id} from story {story_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/impacts/story-test-cases/<story_id>', methods=['GET'])
def get_story_test_case_impacts(story_id):
    """Get details of how test cases in this story were impacted by other stories"""
    try:
        project_id = request.args.get('project_id')
        if not project_id:
            return jsonify({'error': 'project_id is required as query parameter'}), 400

        print(f"DEBUG: Starting story test case impacts fetch for story {story_id} in project {project_id}")
        
        # Get story description first to check if story exists
        with Config.get_postgres_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                # First get the impacted test cases count directly from the database
                cursor.execute("""
                    SELECT COUNT(DISTINCT original_test_case_id) as impacted_count
                    FROM test_case_impacts
                    WHERE original_story_id = %s
                    AND project_id = %s
                    AND impact_status = 'active'
                """, (story_id, project_id))
                db_impacted_count = cursor.fetchone()['impacted_count']

                cursor.execute("""
                    SELECT story_description, test_case_json
                    FROM test_cases
                    WHERE story_id = %s
                """, (story_id,))
                story_info = cursor.fetchone()

                if not story_info:
                    return jsonify({'error': 'Story not found'}), 404

                print("DEBUG: Found story info")
                story_info = dict(story_info)
                
                # Handle test_case_json which could be either string or dict
                test_case_json = story_info['test_case_json']
                if isinstance(test_case_json, str):
                    try:
                        test_case_json = json.loads(test_case_json)
                    except Exception as e:
                        print(f"DEBUG: Error parsing test_case_json string: {e}")
                        test_case_json = {'test_cases': []}
                elif not isinstance(test_case_json, dict):
                    print(f"DEBUG: Unexpected test_case_json type: {type(test_case_json)}")
                    test_case_json = {'test_cases': []}
                
                test_cases = test_case_json.get('test_cases', [])
                total_test_cases = len(test_cases)
                test_case_ids = [tc.get('id') for tc in test_cases]
                print(f"DEBUG: Found {total_test_cases} test cases with IDs: {test_case_ids}")

                # Get all impacts for these test cases
                if test_case_ids:
                    placeholders = ','.join(['%s'] * len(test_case_ids))
                    cursor.execute(f"""
                        SELECT 
                            tci.original_test_case_id,
                            tci.impact_id,
                            tci.new_story_id,
                            new_tc.story_description,
                            tci.impact_created_on,
                            tci.impact_severity,
                            tci.impact_priority,
                            tci.impact_details,
                            tci.impact_analysis_json
                        FROM test_case_impacts tci
                        JOIN test_cases new_tc ON new_tc.story_id = tci.new_story_id
                        WHERE tci.project_id = %s 
                        AND tci.original_test_case_id IN ({placeholders})
                        AND tci.impact_status = 'active'
                        ORDER BY tci.original_test_case_id, tci.impact_created_on DESC
                    """, (project_id,) + tuple(test_case_ids))
                    impacts = cursor.fetchall()
                    print(f"DEBUG: Found {len(impacts)} impacts")
                else:
                    impacts = []

                # Group impacts by test case ID
                impact_map = {}
                for impact in impacts:
                    test_case_id = impact['original_test_case_id']
                    if test_case_id not in impact_map:
                        impact_map[test_case_id] = []
                    
                    # Handle impact_analysis_json
                    impact_analysis = impact['impact_analysis_json']
                    try:
                        if isinstance(impact_analysis, str):
                            impact_analysis = json.loads(impact_analysis)
                        elif hasattr(impact_analysis, 'decode'):
                            impact_analysis = json.loads(impact_analysis.decode())
                    except Exception as e:
                        print(f"DEBUG: Error parsing impact_analysis_json: {e}")
                        impact_analysis = str(impact_analysis)

                    formatted_impact = {
                        'impact_id': str(impact['impact_id']),
                        'impacting_story_id': str(impact['new_story_id']),
                        'impacting_story_description': str(impact['story_description']) if impact['story_description'] else '',
                        'impact_created_on': impact['impact_created_on'].isoformat() if isinstance(impact['impact_created_on'], datetime) else str(impact['impact_created_on']) if impact['impact_created_on'] else None,
                        'impact_severity': str(impact['impact_severity']) if impact['impact_severity'] else '',
                        'impact_priority': str(impact['impact_priority']) if impact['impact_priority'] else '',
                        'impact_details': str(impact['impact_details']) if impact['impact_details'] else '',
                        'impact_analysis_json': json.dumps(impact_analysis) if isinstance(impact_analysis, (dict, list)) else str(impact_analysis)
                    }
                    impact_map[test_case_id].append(formatted_impact)

                # Build response with all test cases
                impacted_test_cases = []
                for tc in test_cases:
                    tc_id = tc.get('id')
                    steps = tc.get('steps', [])
                    steps_str = json.dumps(steps) if isinstance(steps, (list, dict)) else str(steps)
                    
                    test_case = {
                        'test_case_id': str(tc_id),
                        'original_title': str(tc.get('title', '')),
                        'original_expected_result': str(tc.get('expected_result', '')),
                        'original_steps': steps_str,
                        'impacts': impact_map.get(tc_id, [])  # Get impacts from map if they exist, empty list if not
                    }
                    impacted_test_cases.append(test_case)

                # Use the database count instead of calculating it here
                print(f"DEBUG: Using database count - {db_impacted_count} impacted test cases")
                
                # Create response structure
                response = {
                    'story_id': str(story_id),
                    'story_description': str(story_info['story_description']) if story_info['story_description'] else '',
                    'total_test_cases': str(total_test_cases),
                    'impacted_test_cases_count': str(db_impacted_count),
                    'impact_percentage': str(round((db_impacted_count / total_test_cases * 100) if total_test_cases > 0 else 0, 2)),
                    'impacted_test_cases': impacted_test_cases,
                    'severity_summary': {
                        'high': str(len([tc for tc in impacted_test_cases if any(i['impact_severity'] == 'high' for i in tc['impacts'])])),
                        'medium': str(len([tc for tc in impacted_test_cases if any(i['impact_severity'] == 'medium' for i in tc['impacts'])])),
                        'low': str(len([tc for tc in impacted_test_cases if any(i['impact_severity'] == 'low' for i in tc['impacts'])]))
                    }
                }
                
                return jsonify(response), 200

    except Exception as e:
        print(f"❌ Error fetching story test case impacts: {e}")
        return jsonify({'error': str(e)}), 500

@stories_bp.route('/impacts/details/<story_id>', methods=['GET'])
def get_story_impact_details(story_id):
    """Get detailed impact information for a story"""
    try:
        project_id = request.args.get('project_id')
        if not project_id:
            return jsonify({'error': 'project_id is required as query parameter'}), 400

        db_service = get_db_service()
        with Config.get_postgres_connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                # Get story details first
                cursor.execute("""
                    SELECT story_description, test_case_json
                    FROM test_cases
                    WHERE story_id = %s
                """, (story_id,))
                story_info = cursor.fetchone()

                if not story_info:
                    return jsonify({'error': 'Story not found'}), 404

                # Get all test cases and their impacts
                cursor.execute("""
                    WITH story_test_cases AS (
                        SELECT 
                            story_id,
                            jsonb_array_elements(test_case_json->'test_cases') as test_case,
                            (jsonb_array_elements(test_case_json->'test_cases')->>'id') as test_case_id
                        FROM test_cases
                        WHERE story_id = %s
                    ),
                    impact_details AS (
                        SELECT 
                            tc.test_case_id,
                            tc.test_case->>'title' as test_case_title,
                            tc.test_case->>'expected_result' as original_expected_result,
                            tc.test_case->'steps' as original_steps,
                            json_agg(
                                CASE WHEN tci.impact_id IS NOT NULL THEN
                                    json_build_object(
                                        'impact_id', tci.impact_id,
                                        'impacting_story_id', tci.new_story_id,
                                        'impact_created_on', tci.impact_created_on,
                                        'impact_severity', tci.impact_severity,
                                        'impact_priority', tci.impact_priority,
                                        'impact_details', tci.impact_details,
                                        'impact_analysis_json', tci.impact_analysis_json
                                    )
                                ELSE NULL
                                END
                            ) FILTER (WHERE tci.impact_id IS NOT NULL) as impacts
                        FROM story_test_cases tc
                        LEFT JOIN test_case_impacts tci ON tci.original_test_case_id = tc.test_case_id
                            AND tci.project_id = %s
                            AND tci.impact_status = 'active'
                        GROUP BY tc.test_case_id, tc.test_case
                    )
                    SELECT 
                        test_case_id,
                        test_case_title,
                        original_expected_result,
                        original_steps,
                        impacts,
                        impacts IS NOT NULL as is_impacted,
                        CASE 
                            WHEN impacts IS NULL THEN 'none'
                            WHEN impacts::text LIKE '%%"impact_severity":"high"%%' THEN 'high'
                            WHEN impacts::text LIKE '%%"impact_severity":"medium"%%' THEN 'medium'
                            ELSE 'low'
                        END as highest_severity
                    FROM impact_details
                    ORDER BY 
                        is_impacted DESC,
                        CASE highest_severity 
                            WHEN 'high' THEN 1
                            WHEN 'medium' THEN 2
                            WHEN 'low' THEN 3
                            ELSE 4
                        END,
                        test_case_title
                """, (story_id, project_id))
                
                test_cases = cursor.fetchall()

                # Calculate summary statistics
                total_test_cases = len(json.loads(story_info['test_case_json'])['test_cases'])
                impacted_test_cases = sum(1 for tc in test_cases if tc['is_impacted'])
                severity_counts = {
                    'high': sum(1 for tc in test_cases if tc['highest_severity'] == 'high'),
                    'medium': sum(1 for tc in test_cases if tc['highest_severity'] == 'medium'),
                    'low': sum(1 for tc in test_cases if tc['highest_severity'] == 'low')
                }

                response = {
                    'story_id': story_id,
                    'story_description': story_info['story_description'],
                    'total_test_cases': total_test_cases,
                    'impacted_test_cases_count': impacted_test_cases,
                    'impact_percentage': round((impacted_test_cases / total_test_cases * 100) if total_test_cases > 0 else 0, 2),
                    'severity_summary': severity_counts,
                    'test_cases': [
                        {
                            'test_case_id': tc['test_case_id'],
                            'title': tc['test_case_title'],
                            'expected_result': tc['original_expected_result'],
                            'steps': tc['original_steps'],
                            'is_impacted': tc['is_impacted'],
                            'highest_severity': tc['highest_severity'],
                            'impacts': tc['impacts'] if tc['impacts'] else []
                        } for tc in test_cases
                    ]
                }

                return jsonify(response), 200

    except Exception as e:
        print(f"❌ Error fetching story impact details: {e}")
        return jsonify({'error': str(e)}), 500 
"""
AWS S3 + Async Textract Integration
Handles uploading PDFs to S3 and using Textract StartDocumentTextDetection async API
"""
import boto3
import time
import uuid
from typing import Dict, Any, Optional
from botocore.exceptions import ClientError
from app.config import settings


class S3TextractAsyncHandler:
    """Handle S3 uploads and async Textract jobs"""
    
    def __init__(self):
        """Initialize S3 and Textract clients with S3-specific credentials"""
        # Use S3-specific credentials (separate account)
        self.s3_client = boto3.client(
            's3',
            region_name=getattr(settings, 'S3_REGION', 'ap-southeast-1'),
            aws_access_key_id=getattr(settings, 'S3_ACCESS_KEY_ID'),
            aws_secret_access_key=getattr(settings, 'S3_SECRET_ACCESS_KEY')
        )
        
        # Textract client uses S3 bucket region
        self.textract_client = boto3.client(
            'textract',
            region_name=getattr(settings, 'S3_REGION', 'ap-southeast-1'),
            aws_access_key_id=getattr(settings, 'S3_ACCESS_KEY_ID'),
            aws_secret_access_key=getattr(settings, 'S3_SECRET_ACCESS_KEY')
        )
        
        self.bucket_name = getattr(settings, 'S3_BUCKET_NAME', None) or getattr(settings, 'AWS_S3_BUCKET', None)
        if not self.bucket_name:
            raise ValueError("S3_BUCKET_NAME or AWS_S3_BUCKET is not configured in settings")
    
    def upload_pdf_to_s3(self, file_path: str) -> str:
        """
        Upload PDF to S3 and return the S3 key
        
        Args:
            file_path: Local path to PDF file
            
        Returns:
            S3 object key (path in bucket)
        """
        try:
            # Generate unique key to avoid collisions
            file_key = f"textract-input/{uuid.uuid4()}_{int(time.time())}.pdf"
            
            print(f"DEBUG: Uploading PDF to S3: s3://{self.bucket_name}/{file_key}")
            
            self.s3_client.upload_file(
                file_path,
                self.bucket_name,
                file_key
            )
            
            print(f"DEBUG: Successfully uploaded PDF to S3: {file_key}")
            return file_key
            
        except ClientError as e:
            raise ValueError(f"Failed to upload PDF to S3: {str(e)}")
    
    def start_async_textract_job(self, s3_key: str, max_retries: int = 5) -> str:
        """
        Start async Textract job for PDF in S3
        
        Args:
            s3_key: S3 object key (path)
            max_retries: Number of retries on rate limit
            
        Returns:
            Job ID
        """
        for attempt in range(max_retries):
            try:
                print(f"DEBUG: Starting async Textract job for S3 key: {s3_key}")
                
                response = self.textract_client.start_document_text_detection(
                    DocumentLocation={
                        'S3Object': {
                            'Bucket': self.bucket_name,
                            'Name': s3_key
                        }
                    }
                )
                
                job_id = response['JobId']
                print(f"DEBUG: Async Textract job started. Job ID: {job_id}")
                return job_id
                
            except ClientError as e:
                error_code = e.response.get('Error', {}).get('Code', '')
                
                if error_code == 'ProvisionedThroughputExceededException' and attempt < max_retries - 1:
                    wait_time = (2 ** attempt)  # Exponential backoff
                    print(f"DEBUG: [RATE LIMIT] Job start hit throughput limit. Backoff {wait_time}s (retry {attempt + 1}/{max_retries})")
                    time.sleep(wait_time)
                    continue
                else:
                    raise ValueError(f"Failed to start async Textract job: {str(e)}")
        
        raise ValueError(f"Max retries exceeded for starting async Textract job")
    
    def poll_job_completion(self, job_id: str, max_wait_seconds: int = 600) -> Dict[str, Any]:
        """
        Poll for async Textract job completion
        
        Args:
            job_id: Textract job ID
            max_wait_seconds: Maximum time to wait (default 10 minutes)
            
        Returns:
            Job result dictionary with extracted text
        """
        start_time = time.time()
        poll_interval = 1  # Check every 1 second (optimized for faster job completion detection)
        
        while True:
            if time.time() - start_time > max_wait_seconds:
                raise ValueError(f"Async Textract job {job_id} timed out after {max_wait_seconds} seconds")
            
            try:
                status_response = self.textract_client.get_document_text_detection(JobId=job_id)
            except ClientError as e:
                error_code = e.response.get('Error', {}).get('Code', '')
                if error_code == 'ProvisionedThroughputExceededException':
                    print(f"DEBUG: [RATE LIMIT] Job status check hit limit. Waiting...")
                    time.sleep(2)
                    continue
                else:
                    raise
            
            status = status_response['JobStatus']
            
            if status == 'SUCCEEDED':
                print(f"DEBUG: Async Textract job {job_id} completed successfully")
                
                # Extract text from all blocks
                all_text_blocks = []
                pages_processed = set()
                
                # Get first page results
                blocks = status_response.get('Blocks', [])
                for block in blocks:
                    if block.get('BlockType') == 'LINE':
                        text = block.get('Text', '').strip()
                        if text:
                            page_num = block.get('Page', 1)
                            pages_processed.add(page_num)
                            all_text_blocks.append((page_num, text))
                
                # Get remaining pages if any
                next_token = status_response.get('NextToken')
                while next_token:
                    try:
                        next_response = self.textract_client.get_document_text_detection(
                            JobId=job_id,
                            NextToken=next_token
                        )
                    except ClientError as e:
                        error_code = e.response.get('Error', {}).get('Code', '')
                        if error_code == 'ProvisionedThroughputExceededException':
                            print(f"DEBUG: [RATE LIMIT] Next token request hit limit. Waiting...")
                            time.sleep(2)
                            continue
                        else:
                            raise
                    
                    blocks = next_response.get('Blocks', [])
                    for block in blocks:
                        if block.get('BlockType') == 'LINE':
                            text = block.get('Text', '').strip()
                            if text:
                                page_num = block.get('Page', 1)
                                pages_processed.add(page_num)
                                all_text_blocks.append((page_num, text))
                    next_token = next_response.get('NextToken')
                
                # Group by page and format
                pages_dict = {}
                for page_num, text in all_text_blocks:
                    if page_num not in pages_dict:
                        pages_dict[page_num] = []
                    pages_dict[page_num].append(text)
                
                # Format text with page markers
                formatted_pages = []
                for page_num in sorted(pages_dict.keys()):
                    page_text = f"--- Page {page_num} ---\n" + "\n".join(pages_dict[page_num])
                    formatted_pages.append(page_text)
                
                combined_text = "\n\n".join(formatted_pages)
                
                if not combined_text.strip():
                    raise ValueError(f"No text could be extracted from PDF using async Textract")
                
                print(f"DEBUG: Successfully extracted {len(combined_text)} characters from {len(pages_processed)} page(s) using async Textract API")
                
                return {
                    "raw_text": combined_text,
                    "tables": [],
                    "forms": [],
                    "queries": [],
                    "blocks": []
                }
                
            elif status == 'FAILED':
                error_message = status_response.get('StatusMessage', 'Unknown error')
                raise ValueError(f"Async Textract job {job_id} failed: {error_message}")
                
            elif status in ['IN_PROGRESS', 'SUBMITTED']:
                print(f"DEBUG: Async job {job_id} status: {status}. Polling again in {poll_interval}s...")
                time.sleep(poll_interval)
                continue
            else:
                raise ValueError(f"Unexpected job status: {status}")
    
    def cleanup_s3_file(self, s3_key: str) -> None:
        """
        Delete PDF from S3 after processing
        
        Args:
            s3_key: S3 object key to delete
        """
        try:
            print(f"DEBUG: Cleaning up S3 file: {s3_key}")
            self.s3_client.delete_object(
                Bucket=self.bucket_name,
                Key=s3_key
            )
            print(f"DEBUG: Successfully deleted S3 file: {s3_key}")
        except ClientError as e:
            print(f"WARNING: Failed to delete S3 file {s3_key}: {str(e)}")
    
    def extract_text_using_async_api(self, file_path: str) -> Dict[str, Any]:
        """
        Complete workflow: upload PDF to S3, start async job, poll, return results
        
        Args:
            file_path: Local path to PDF
            
        Returns:
            Dictionary with extracted text and metadata
        """
        s3_key = None
        try:
            # Upload to S3
            s3_key = self.upload_pdf_to_s3(file_path)
            
            # Start async Textract job
            job_id = self.start_async_textract_job(s3_key)
            
            # Poll for completion and get results
            result = self.poll_job_completion(job_id)
            
            # Cleanup S3 file
            self.cleanup_s3_file(s3_key)
            
            return result
            
        except Exception as e:
            # Cleanup S3 file on error
            if s3_key:
                try:
                    self.cleanup_s3_file(s3_key)
                except:
                    pass
            raise

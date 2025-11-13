import os
import aiofiles
from typing import Optional
from fastapi import UploadFile
from app.config import settings
import uuid
from pathlib import Path


class FileHandler:
    """Utility for handling file uploads"""
    
    @staticmethod
    def ensure_upload_dir():
        """Ensure upload directory exists"""
        upload_dir = Path(settings.UPLOAD_DIR)
        upload_dir.mkdir(parents=True, exist_ok=True)
        return upload_dir
    
    @staticmethod
    def get_file_extension(filename: str) -> str:
        """Get file extension from filename"""
        return filename.split('.')[-1].lower() if '.' in filename else ''
    
    @staticmethod
    def is_allowed_file(filename: str) -> bool:
        """Check if file extension is allowed"""
        ext = FileHandler.get_file_extension(filename)
        return ext in settings.ALLOWED_EXTENSIONS
    
    @staticmethod
    async def save_uploaded_file(
        file: UploadFile,
        case_id: int,
        tob_type: str
    ) -> tuple[str, str]:
        """
        Save uploaded file and return (file_path, file_name)
        
        Returns:
            tuple: (full_file_path, original_file_name)
        """
        # Validate file extension
        if not FileHandler.is_allowed_file(file.filename):
            raise ValueError(
                f"File type not allowed. Allowed types: {', '.join(settings.ALLOWED_EXTENSIONS)}"
            )
        
        # Ensure upload directory exists
        upload_dir = FileHandler.ensure_upload_dir()
        
        # Create case-specific directory
        case_dir = upload_dir / f"case_{case_id}"
        case_dir.mkdir(exist_ok=True)
        
        # Generate unique filename
        file_ext = FileHandler.get_file_extension(file.filename)
        unique_filename = f"{tob_type}_{uuid.uuid4().hex[:8]}.{file_ext}"
        file_path = case_dir / unique_filename
        
        # Save file
        async with aiofiles.open(file_path, 'wb') as f:
            content = await file.read()
            
            # Check file size
            if len(content) > settings.MAX_UPLOAD_SIZE:
                raise ValueError(
                    f"File size exceeds maximum allowed size of {settings.MAX_UPLOAD_SIZE / 1024 / 1024}MB"
                )
            
            await f.write(content)
        
        return str(file_path), file.filename
    
    @staticmethod
    def get_file_size(file_path: str) -> int:
        """Get file size in bytes"""
        return os.path.getsize(file_path)


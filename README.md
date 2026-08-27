# ARCHIVOS TOOLBOX PRO

Herramienta de consola multiplataforma para administrar archivos ZIP y dividir o reconstruir archivos grandes con verificación de integridad.

## Funciones

- Comprimir archivos individuales.
- Comprimir archivos y borrar el original únicamente después de verificar el ZIP.
- Crear ZIP con contraseña mediante 7-Zip o p7zip.
- Comprimir carpetas completas.
- Generar un collage JPG con las mejores imágenes de cada carpeta.
- Dividir archivos grandes en partes de 700 MB, 1 GB, 2 GB, 3900 MB o un tamaño personalizado.
- Reconstruir partes y comprobar el resultado mediante SHA-256.
- Comprimir un archivo y dividir automáticamente el ZIP.
- Simular operaciones con el modo DRY-RUN.
- Registrar resultados en un archivo de log.

## Compatibilidad

- Windows 10 y Windows 11.
- Linux, incluyendo Linux Mint y Ubuntu.
- macOS.
- Python 3.10 o posterior.
- No utiliza VENV ni crea entornos virtuales.

## Descargar

Descarga [ARCHIVOS_TOOLBOX_PRO.py](./ARCHIVOS_TOOLBOX_PRO.py) y guárdalo en la carpeta donde quieras trabajar.

## Ejecutar en Windows

Abre CMD o PowerShell en la carpeta del programa:

```bat
py ARCHIVOS_TOOLBOX_PRO.py
```

También puedes abrirlo con doble clic si los archivos `.py` están asociados con Python.

## Ejecutar en Linux

```bash
python3 ARCHIVOS_TOOLBOX_PRO.py
```

Para permitir su ejecución directa:

```bash
chmod +x ARCHIVOS_TOOLBOX_PRO.py
./ARCHIVOS_TOOLBOX_PRO.py
```

## Dependencias opcionales

Las funciones de ZIP normal y Split/Join funcionan únicamente con Python.

### Collages JPG

```bash
python -m pip install -r requirements.txt
```

En Windows también puedes usar:

```bat
py -m pip install pillow
```

### ZIP con contraseña

Windows: instala [7-Zip](https://www.7-zip.org/).

Linux Mint o Ubuntu:

```bash
sudo apt install p7zip-full
```

## Seguridad e integridad

- Cada ZIP se comprueba antes de considerarse correcto.
- El modo de borrado elimina el original solamente después de verificar el ZIP.
- Split genera un manifiesto JSON con el SHA-256 del archivo y de cada parte.
- Join detecta partes alteradas, incompletas o corruptas.
- Una reconstrucción sin manifiesto se conserva, pero se identifica como no verificada contra el original.

## Versión

Versión inicial: **1.0.0**
